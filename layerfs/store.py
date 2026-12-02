"""layerfs —— 用本地文件实现的只读基础卷 + 可写工作层（写时复制）存储。

概念模型
--------
- 基础卷（volume）：不可变目录树。除了全量卷（base/flat）外，层卷（layer）只保存
  本层新增/修改的文件，并通过 parent 指针串成分层链；读取时逐层解析（新层优先）。
- 遮盖（whiteout）：记录 {path, kind}，把下层同名文件（或整个目录子树）从视图中抹掉。
- 任务（task）：从某个基础卷开工的可写工作层 = upper 目录（新/改文件的全量副本）
  + 遮盖表 + 重命名日志。任务视图 = 工作层优先，其次基础卷链。
- 发布（publish）：把任务的部分或全部变更三方合并到当前 HEAD，生成新的层卷。
  合并识别目录重命名与另一侧同目录写入等冲突；全程写 journal，中断后可恢复重试。
- 扁平化（flatten）：把一条分层链物化成单层全量卷，读取不再需要逐层查找。

目录布局
--------
<root>/
  HEAD                     当前头卷 id（原子替换更新）
  volumes/<vid>/meta.json  卷元数据（parent、files 哈希、whiteouts、renames）
  volumes/<vid>/tree/...   本层文件内容
  tasks/<tid>/meta.json    任务元数据（base 卷 id）
  tasks/<tid>/state.json   任务遮盖表 + 重命名日志
  tasks/<tid>/upper/...    任务工作层文件
  journals/<jid>.json      发布/扁平化的崩溃恢复日志
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

__all__ = [
    "Store",
    "Task",
    "Conflict",
    "ConflictError",
    "LayerFSError",
    "NotFoundError",
    "InjectedFault",
    "RecoveryConflictError",
]


# ---------------------------------------------------------------- 错误类型

class LayerFSError(Exception):
    """layerfs 所有错误的基类。"""


class NotFoundError(LayerFSError):
    """路径在指定视图中不存在（或已被遮盖）。"""


class InjectedFault(LayerFSError):
    """调试用的故障注入，模拟发布/合并过程中的崩溃。"""


class RecoveryConflictError(LayerFSError):
    """恢复时发现 HEAD 已被其他发布推进且卷已提交，无法自动重放，需人工介入。"""


@dataclass
class Conflict:
    """一条合并冲突。kind 取值：
    both_modified         两侧都修改了同一文件且内容不同
    delete_vs_modify      一侧删除（或遮盖所在目录），另一侧修改
    dir_rename_vs_write   一侧重命名了目录，另一侧仍在原目录下写入
    dir_rename_vs_delete  一侧重命名了目录，另一侧删除了目录内的文件
    both_renamed          两侧把同一目录/文件重命名到了不同位置
    """
    kind: str
    path: str
    detail: str

    def __str__(self) -> str:  # 冲突提示（人读）
        return f"[{self.kind}] {self.path}: {self.detail}"


class ConflictError(LayerFSError):
    """合并发现冲突，发布被拒绝。携带完整的冲突报告。"""

    def __init__(self, conflicts):
        self.conflicts = list(conflicts)
        msg = "合并冲突，发布被拒绝：\n" + "\n".join(f"  - {c}" for c in self.conflicts)
        super().__init__(msg)


# ---------------------------------------------------------------- 路径与遮盖工具

def _norm(p) -> str:
    """规范化逻辑路径：POSIX 风格、相对、禁止 ..。空路径表示根。"""
    pp = PurePosixPath(str(p))
    if pp.is_absolute() or ".." in pp.parts:
        raise ValueError(f"非法路径: {p!r}")
    s = str(pp)
    return "" if s == "." else s


def _under(p: str, d: str) -> bool:
    """p 等于 d 或位于目录 d 之下。"""
    return p == d or p.startswith(d + "/")


def _parent(p: str) -> str:
    par = str(PurePosixPath(p).parent)
    return "" if par == "." else par


def _covered(whiteouts, p: str) -> bool:
    """路径 p 是否被遮盖表覆盖（文件精确遮盖，或目录遮盖的前缀）。"""
    for w in whiteouts:
        if w["kind"] == "file" and w["path"] == p:
            return True
        if w["kind"] == "dir" and _under(p, w["path"]):
            return True
    return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fold_listdir(layers, p: str) -> dict:
    """旧→新逐层折叠目录项。layers: [(tree_dir: Path, whiteouts: list)]。

    每层语义：目录本身被遮盖 → 清空下层累积（本层可再重建）；
    子项遮盖 → 移除下层同名项；本层 tree 中的项 → 覆盖加入。
    """
    visible: dict[str, str] = {}
    for tree, whiteouts in layers:
        if _covered(whiteouts, p):
            visible.clear()
        for w in whiteouts:
            if _parent(w["path"]) == p:
                visible.pop(PurePosixPath(w["path"]).name, None)
        d = tree / p if p else tree
        if d.is_dir():
            for child in sorted(d.iterdir()):
                visible[child.name] = "dir" if child.is_dir() else "file"
    return visible


def _effective_renames(renames, whiteouts):
    """把重命名日志折叠成净效果：A→B、B→C 合并为 A→C；目标又被遮盖的丢弃。"""
    mapping = {}
    order = []
    for r in renames:
        mapping[r["src"]] = (r["dst"], r["kind"])
        order.append(r["src"])
    eff = []
    for src in order:
        dst, kind = mapping[src]
        seen = {src}
        while dst in mapping and dst not in seen:
            seen.add(dst)
            dst, kind = mapping[dst]
        if not _covered(whiteouts, dst):
            eff.append({"src": src, "dst": dst, "kind": kind})
    return eff


def _detect_conflicts(ours, theirs):
    """三方合并的冲突检测。ours/theirs: {files: {p: sha}, whiteouts, renames}。"""
    conflicts: list[Conflict] = []
    seen: set[tuple[str, str]] = set()

    def add(kind, path, detail):
        if (kind, path) not in seen:
            seen.add((kind, path))
            conflicts.append(Conflict(kind, path, detail))

    of, tf = ours["files"], theirs["files"]
    ow, tw = ours["whiteouts"], theirs["whiteouts"]
    our_dir_renames = [r for r in ours["renames"] if r["kind"] == "dir"]
    their_dir_renames = [r for r in theirs["renames"] if r["kind"] == "dir"]

    def under_any_rename(p, renames):
        return any(_under(p, r["src"]) for r in renames)

    # 1. 同文件双向修改
    both_modified = set()
    for p in sorted(of.keys() & tf.keys()):
        if of[p] != tf[p]:
            both_modified.add(p)
            add("both_modified", p, "两侧都修改了同一文件且内容不一致")

    # 2. 删除 vs 修改（落在对方重命名目录下的交给规则 3 报告，提示更准）
    for p in sorted(of):
        if p in both_modified or under_any_rename(p, their_dir_renames):
            continue
        if _covered(tw, p):
            add("delete_vs_modify", p, "本任务修改了该文件，但另一侧已将其（或其所在目录）删除")
    for p in sorted(tf):
        if p in both_modified or under_any_rename(p, our_dir_renames):
            continue
        if _covered(ow, p):
            add("delete_vs_modify", p, "另一侧修改了该文件，但本任务已将其（或其所在目录）删除")

    # 3. 目录重命名 vs 另一侧在原目录下的写入/删除
    for r in their_dir_renames:
        for p in sorted(of):
            if _under(p, r["src"]):
                add("dir_rename_vs_write", p,
                    f"目录 {r['src']}/ 已被另一侧重命名为 {r['dst']}/，本任务却在原目录下写入文件")
        for w in ow:
            if _under(w["path"], r["src"]):
                add("dir_rename_vs_delete", w["path"],
                    f"目录 {r['src']}/ 已被另一侧重命名为 {r['dst']}/，本任务却删除了其中的文件")
    for r in our_dir_renames:
        for p in sorted(tf):
            if _under(p, r["src"]):
                add("dir_rename_vs_write", p,
                    f"本任务将目录 {r['src']}/ 重命名为 {r['dst']}/，另一侧却在原目录下写入文件")
        for w in tw:
            if _under(w["path"], r["src"]):
                add("dir_rename_vs_delete", w["path"],
                    f"本任务将目录 {r['src']}/ 重命名为 {r['dst']}/，另一侧却删除了其中的文件")

    # 4. 同一对象被重命名到不同目标
    for r1 in ours["renames"]:
        for r2 in theirs["renames"]:
            if r1["src"] == r2["src"] and r1["dst"] != r2["dst"]:
                what = "目录" if r1["kind"] == "dir" else "文件"
                add("both_renamed", r1["src"],
                    f"两侧把同一{what}重命名到不同位置：{r1['dst']} 与 {r2['dst']}")
    return conflicts


def _remap_fn(dir_renames):
    """根据对方的目录重命名，生成路径改写函数（跟随重命名）。"""
    def remap(p: str) -> str:
        for r in dir_renames:
            if _under(p, r["src"]):
                suffix = p[len(r["src"]):].lstrip("/")
                return r["dst"] + ("/" + suffix if suffix else "")
        return p
    return remap


def _filter_delta(delta, paths):
    """部分发布：只保留落在指定路径下的变更。重命名需两侧都被选中才随卷记录。"""
    paths = [_norm(q) for q in paths]

    def hit(p):
        return any(_under(p, q) for q in paths)

    return {
        "files": {p: h for p, h in delta["files"].items() if hit(p)},
        "whiteouts": [w for w in delta["whiteouts"] if hit(w["path"])],
        "renames": [r for r in delta["renames"] if hit(r["src"]) and hit(r["dst"])],
    }


# ---------------------------------------------------------------- 存储

class Store:
    """卷与任务的总管理器。打开时自动清理暂存目录并恢复未完成的发布。"""

    def __init__(self, root):
        self.root = Path(root)
        self.volumes_dir = self.root / "volumes"
        self.tasks_dir = self.root / "tasks"
        self.journals_dir = self.root / "journals"
        for d in (self.volumes_dir, self.tasks_dir, self.journals_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._meta_cache: dict[str, dict] = {}   # 卷不可变，元数据可安全缓存
        self._faults: set[str] = set()           # 故障注入点（测试用）
        head_file = self.root / "HEAD"
        if not head_file.exists():
            genesis = self._fresh_id("v")
            gdir = self.volumes_dir / genesis
            (gdir / "tree").mkdir(parents=True)
            self._write_json(gdir / "meta.json", {
                "id": genesis, "parent": None, "kind": "base",
                "created": time.time(), "message": "genesis（空基础卷）",
                "files": {}, "whiteouts": [], "renames": [],
            })
            self._write_text_atomic(head_file, genesis)
        # 上次异常退出可能残留的暂存卷目录，直接清理（未提交即不可见）
        for tmp in self.volumes_dir.glob(".tmp-*"):
            shutil.rmtree(tmp, ignore_errors=True)
        self.recover()

    # ---------------- 基础设施 ----------------

    @staticmethod
    def _fresh_id(prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:12]}"

    @staticmethod
    def _write_json(path: Path, obj):
        tmp = path.parent / (path.name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)  # 原子替换

    @staticmethod
    def _read_json(path: Path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    @classmethod
    def _write_text_atomic(cls, path: Path, text: str):
        tmp = path.parent / (path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def _maybe_fault(self, point: str):
        if point in self._faults:
            self._faults.discard(point)
            raise InjectedFault(f"注入故障: {point}")

    def debug_inject_fault(self, point: str):
        """在发布的指定步骤后注入一次性崩溃：
        after_stage / after_commit / after_head / after_task_update。"""
        self._faults.add(point)

    # ---------------- 头卷与版本 ----------------

    def head(self) -> str:
        return (self.root / "HEAD").read_text(encoding="utf-8").strip()

    def _set_head(self, vid: str):
        self._write_text_atomic(self.root / "HEAD", vid)

    def _resolve_vid(self, vid) -> str:
        return self.head() if vid in (None, "HEAD") else vid

    def versions(self):
        """按创建时间列出全部基础卷（版本）。"""
        metas = []
        for d in self.volumes_dir.iterdir():
            if d.is_dir() and not d.name.startswith("."):
                metas.append(self._vol_meta(d.name))
        metas.sort(key=lambda m: (m["created"], m["id"]))
        return metas

    # ---------------- 卷读取（逐层解析） ----------------

    def _vol_meta(self, vid: str) -> dict:
        if vid not in self._meta_cache:
            self._meta_cache[vid] = self._read_json(self.volumes_dir / vid / "meta.json")
        return self._meta_cache[vid]

    def _vol_tree(self, vid: str) -> Path:
        return self.volumes_dir / vid / "tree"

    def _chain(self, vid: str):
        """新→旧依次产出各层元数据。"""
        while vid is not None:
            meta = self._vol_meta(vid)
            yield meta
            vid = meta["parent"]

    def kind_at(self, vid, p) -> str | None:
        """路径在指定卷视图中的类型：'file' / 'dir' / None（不存在或被遮盖）。"""
        vid = self._resolve_vid(vid)
        p = _norm(p)
        if p == "":
            return "dir"
        for meta in self._chain(vid):
            t = self._vol_tree(meta["id"])
            if (t / p).is_file():
                return "file"
            if (t / p).is_dir():
                return "dir"
            if _covered(meta.get("whiteouts", []), p):
                return None
        return None

    def read_file_at(self, vid, p) -> bytes:
        """版本读取：解析指定卷视图中的文件内容。"""
        vid = self._resolve_vid(vid)
        p = _norm(p)
        for meta in self._chain(vid):
            f = self._vol_tree(meta["id"]) / p
            if f.is_file():
                return f.read_bytes()
            if _covered(meta.get("whiteouts", []), p):
                break
        raise NotFoundError(f"卷 {vid} 中不存在: {p}")

    def read_text_at(self, vid, p) -> str:
        return self.read_file_at(vid, p).decode("utf-8")

    def listdir_at(self, vid, p="") -> dict:
        """版本读取：指定卷视图中目录的名字 → 类型映射。"""
        vid = self._resolve_vid(vid)
        p = _norm(p)
        layers = [
            (self._vol_tree(m["id"]), m.get("whiteouts", []))
            for m in reversed(list(self._chain(vid)))
        ]
        return _fold_listdir(layers, p)

    # ---------------- 任务 ----------------

    def create_task(self, task_id=None, base=None) -> "Task":
        """从指定基础卷（默认当前 HEAD）开工一个可写任务。"""
        tid = task_id or self._fresh_id("t")
        tdir = self.tasks_dir / tid
        if tdir.exists():
            raise LayerFSError(f"任务已存在: {tid}")
        base = self._resolve_vid(base)
        if not (self.volumes_dir / base / "meta.json").exists():
            raise NotFoundError(f"基础卷不存在: {base}")
        (tdir / "upper").mkdir(parents=True)
        self._write_json(tdir / "meta.json", {
            "id": tid, "base": base, "created": time.time(), "status": "active",
        })
        self._write_json(tdir / "state.json", {"whiteouts": [], "renames": []})
        return Task(self, tid)

    def get_task(self, task_id) -> "Task":
        tid = task_id.id if isinstance(task_id, Task) else str(task_id)
        if not (self.tasks_dir / tid / "meta.json").exists():
            raise NotFoundError(f"任务不存在: {tid}")
        return Task(self, tid)

    # ---------------- 发布（三方合并 + 崩溃可恢复） ----------------

    def publish(self, task, paths=None, message="", resolve=None):
        """把任务的变更发布为新的基础卷（层卷），并推进 HEAD。

        paths:   只发布这些路径下的变更（部分发布）；None 表示全部。
        resolve: 冲突解决策略。None=遇冲突报错；'retarget'=让落在对方已重命名
                 目录下的写入跟随到新目录名，再重新检测。
        返回新卷 id；无变更可发布时返回 None。
        """
        task = self.get_task(task)
        if isinstance(paths, str):
            paths = [paths]
        if paths is not None:
            paths = [_norm(q) for q in paths]
        if resolve not in (None, "retarget"):
            raise ValueError(f"未知的冲突解决策略: {resolve!r}")

        delta = task._delta()
        if paths is not None:
            delta = _filter_delta(delta, paths)
        if not delta["files"] and not delta["whiteouts"]:
            return None

        j = self._build_publish_journal(
            task, paths, resolve, message,
            volume_id=self._fresh_id("v"), journal_id=self._fresh_id("j"),
        )
        self._write_json(self.journals_dir / f"{j['journal_id']}.json", j)
        return self._run_publish(j)

    def _build_publish_journal(self, task, paths, resolve, message, volume_id, journal_id):
        """计算三方合并，生成（或重建）发布日志。冲突时抛 ConflictError。"""
        delta = task._delta()
        if paths is not None:
            delta = _filter_delta(delta, paths)
        onto = self.head()
        file_map = {p: p for p in delta["files"]}
        vol_whiteouts = list(delta["whiteouts"])
        vol_renames = list(delta["renames"])

        if onto != task.base:
            theirs = self._chain_delta(task.base, onto)
            conflicts = _detect_conflicts(
                {"files": delta["files"], "whiteouts": vol_whiteouts, "renames": vol_renames},
                theirs,
            )
            if conflicts and resolve == "retarget":
                remap = _remap_fn([r for r in theirs["renames"] if r["kind"] == "dir"])
                file_map = {p: remap(p) for p in delta["files"]}
                vol_whiteouts = [
                    {"path": remap(w["path"]), "kind": w["kind"]} for w in delta["whiteouts"]
                ]
                vol_renames = [
                    {"src": remap(r["src"]), "dst": remap(r["dst"]), "kind": r["kind"]}
                    for r in delta["renames"]
                ]
                conflicts = _detect_conflicts(
                    {"files": {file_map[p]: h for p, h in delta["files"].items()},
                     "whiteouts": vol_whiteouts, "renames": vol_renames},
                    theirs,
                )
            if conflicts:
                raise ConflictError(conflicts)

        return {
            "op": "publish",
            "journal_id": journal_id,
            "task": task.id,
            "paths": paths,
            "resolve": resolve,
            "message": message,
            "volume_id": volume_id,
            "onto": onto,
            # src=任务工作层中的路径（清理用），dst=卷内路径（跟随重命名后可能不同）
            "file_ops": [
                {"src": p, "dst": file_map[p], "sha256": h}
                for p, h in sorted(delta["files"].items())
            ],
            "whiteouts": vol_whiteouts,
            "renames": vol_renames,
            "steps_done": [],
            "created": time.time(),
        }

    def _run_publish(self, j):
        """按日志逐步执行发布；每步幂等，崩溃后可由 recover() 续跑。"""
        vid = j["volume_id"]
        tmp = self.volumes_dir / f".tmp-{vid}"
        final = self.volumes_dir / vid
        jpath = self.journals_dir / f"{j['journal_id']}.json"
        done = set(j["steps_done"])

        def mark(step):
            j["steps_done"].append(step)
            done.add(step)
            self._write_json(jpath, j)

        # 1. 暂存：把变更写进临时卷目录（对外不可见）
        if "staged" not in done:
            if tmp.exists():
                shutil.rmtree(tmp)
            (tmp / "tree").mkdir(parents=True)
            upper = self.tasks_dir / j["task"] / "upper"
            for op in j["file_ops"]:
                dst = tmp / "tree" / op["dst"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(upper / op["src"], dst)
            self._write_json(tmp / "meta.json", {
                "id": vid, "parent": j["onto"], "kind": "layer",
                "created": j["created"], "message": j["message"],
                "files": {op["dst"]: op["sha256"] for op in j["file_ops"]},
                "whiteouts": j["whiteouts"], "renames": j["renames"],
                "published_from": j["task"],
            })
            mark("staged")
        self._maybe_fault("after_stage")

        # 2. 提交：原子改名，卷对外可见
        if "committed" not in done:
            if not final.exists():
                os.rename(tmp, final)
            mark("committed")
        self._maybe_fault("after_commit")

        # 3. 推进 HEAD
        if "head" not in done:
            cur = self.head()
            if cur != j["onto"] and cur != vid:
                raise RecoveryConflictError(
                    f"HEAD 已被其他发布推进（{cur}），而卷 {vid} 已提交到 {j['onto']} 之上，"
                    "无法自动重定 HEAD，需要人工介入"
                )
            self._set_head(vid)
            mark("head")
        self._maybe_fault("after_head")

        # 4. 更新任务：清掉已发布的变更，把任务重定基到新卷
        if "task_updated" not in done:
            task = Task(self, j["task"])
            for op in j["file_ops"]:
                f = task.upper / op["src"]
                if f.exists():
                    f.unlink()
                pr = f.parent
                while pr != task.upper and pr.is_dir() and not any(pr.iterdir()):
                    pr.rmdir()
                    pr = pr.parent
            paths = j["paths"]

            def hit(p):
                return paths is None or any(_under(p, q) for q in paths)

            st = task._state()
            st["whiteouts"] = [w for w in st["whiteouts"] if not hit(w["path"])]
            st["renames"] = [
                r for r in st["renames"] if not (hit(r["src"]) and hit(r["dst"]))
            ]
            task._save_state(st)
            task._set_base(vid)
            mark("task_updated")
        self._maybe_fault("after_task_update")

        # 5. 收尾：删除日志
        jpath.unlink(missing_ok=True)
        return vid

    # ---------------- 崩溃恢复 ----------------

    def recover(self):
        """重放所有未完成的发布/扁平化日志。打开 Store 时自动调用，也可手动重试。"""
        for jf in self._journal_files():
            j = self._read_json(jf)
            if j["op"] == "flatten":
                self._run_flatten(j)
                continue
            done = set(j["steps_done"])
            if "committed" not in done and self.head() != j["onto"]:
                # 崩溃期间 HEAD 被其他发布推进：基于新 HEAD 重新做三方合并
                task = Task(self, j["task"])
                rebuilt = self._build_publish_journal(
                    task, j["paths"], j["resolve"], j["message"],
                    volume_id=j["volume_id"], journal_id=j["journal_id"],
                )
                rebuilt["created"] = j["created"]
                j = rebuilt
                tmp = self.volumes_dir / f".tmp-{j['volume_id']}"
                if tmp.exists():
                    shutil.rmtree(tmp)
                self._write_json(jf, j)
            self._run_publish(j)

    def _journal_files(self):
        files = list(self.journals_dir.glob("*.json"))
        files.sort(key=lambda p: (p.stat().st_mtime, p.name))
        return files

    # ---------------- 增量与合并 ----------------

    def _chain_delta(self, base, head):
        """base（不含）→ head（含）之间所有层折叠出的合并增量。"""
        layers = []
        vid = head
        while vid is not None and vid != base:
            meta = self._vol_meta(vid)
            layers.append(meta)
            vid = meta["parent"]
        if vid != base:
            raise LayerFSError(f"{base} 不是 {head} 的祖先，无法合并")
        files, whiteouts, renames = {}, [], []
        for meta in reversed(layers):  # 旧→新折叠
            for w in meta.get("whiteouts", []):
                files = {p: h for p, h in files.items() if not _covered([w], p)}
                whiteouts.append(w)
            for p, h in meta.get("files", {}).items():
                files[p] = h
                # 重新写入抵消同路径的文件遮盖（目录遮盖仍遮盖其他下层文件）
                whiteouts = [
                    w for w in whiteouts
                    if not (w["kind"] == "file" and w["path"] == p)
                ]
            renames.extend(meta.get("renames", []))
        return {
            "files": files,
            "whiteouts": whiteouts,
            "renames": _effective_renames(renames, whiteouts),
        }

    # ---------------- 扁平化 ----------------

    def flatten(self, vid=None, message="flatten", make_head=True):
        """把指定卷（默认 HEAD）的整条分层链物化成单层全量卷。"""
        vid = self._resolve_vid(vid)
        j = {
            "op": "flatten",
            "journal_id": self._fresh_id("j"),
            "source": vid,
            "volume_id": self._fresh_id("v"),
            "message": message,
            "make_head": make_head,
            "steps_done": [],
            "created": time.time(),
        }
        self._write_json(self.journals_dir / f"{j['journal_id']}.json", j)
        return self._run_flatten(j)

    def _run_flatten(self, j):
        vid = j["volume_id"]
        tmp = self.volumes_dir / f".tmp-{vid}"
        final = self.volumes_dir / vid
        jpath = self.journals_dir / f"{j['journal_id']}.json"
        done = set(j["steps_done"])

        def mark(step):
            j["steps_done"].append(step)
            done.add(step)
            self._write_json(jpath, j)

        if "staged" not in done:
            if tmp.exists():
                shutil.rmtree(tmp)
            (tmp / "tree").mkdir(parents=True)
            files_meta = {}

            def materialize(rel):
                for name, kind in self.listdir_at(j["source"], rel).items():
                    child = f"{rel}/{name}" if rel else name
                    if kind == "dir":
                        (tmp / "tree" / child).mkdir(parents=True, exist_ok=True)
                        materialize(child)
                    else:
                        data = self.read_file_at(j["source"], child)
                        out = tmp / "tree" / child
                        out.parent.mkdir(parents=True, exist_ok=True)
                        out.write_bytes(data)
                        files_meta[child] = hashlib.sha256(data).hexdigest()

            materialize("")
            self._write_json(tmp / "meta.json", {
                "id": vid, "parent": None, "kind": "flat",
                "created": j["created"], "message": j["message"],
                "files": files_meta, "whiteouts": [], "renames": [],
                "flattened_from": j["source"],
            })
            mark("staged")
        self._maybe_fault("after_stage")

        if "committed" not in done:
            if not final.exists():
                os.rename(tmp, final)
            mark("committed")
        self._maybe_fault("after_commit")

        if j["make_head"] and "head" not in done:
            # 源之后若有新发布，不能把 HEAD 倒退回去
            if self.head() == j["source"]:
                self._set_head(vid)
            mark("head")

        jpath.unlink(missing_ok=True)
        return vid


# ---------------------------------------------------------------- 任务（可写工作层）

class Task:
    """一个任务的可写工作层：upper 目录 + 遮盖表 + 重命名日志。

    视图解析顺序：upper 文件 → 本层遮盖 → base 卷链（逐层）。
    """

    def __init__(self, store: Store, tid: str):
        self.store = store
        self.id = tid
        self.dir = store.tasks_dir / tid

    def __repr__(self):
        return f"<Task {self.id} base={self.base}>"

    # ---------------- 元数据 ----------------

    @property
    def upper(self) -> Path:
        return self.dir / "upper"

    def _meta(self) -> dict:
        return Store._read_json(self.dir / "meta.json")

    @property
    def base(self) -> str:
        return self._meta()["base"]

    def _set_base(self, vid: str):
        m = self._meta()
        m["base"] = vid
        Store._write_json(self.dir / "meta.json", m)

    def _state(self) -> dict:
        return Store._read_json(self.dir / "state.json")

    def _save_state(self, st: dict):
        Store._write_json(self.dir / "state.json", st)

    # ---------------- 视图读取 ----------------

    def kind(self, p) -> str | None:
        p = _norm(p)
        if p == "":
            return "dir"
        up = self.upper / p
        if up.is_file():
            return "file"
        if up.is_dir():
            return "dir"
        if _covered(self._state()["whiteouts"], p):
            return None
        return self.store.kind_at(self.base, p)

    def exists(self, p) -> bool:
        return self.kind(p) is not None

    def read(self, p) -> bytes:
        p = _norm(p)
        f = self.upper / p
        if f.is_file():
            return f.read_bytes()
        if _covered(self._state()["whiteouts"], p):
            raise NotFoundError(f"任务 {self.id} 中不存在（已遮盖）: {p}")
        return self.store.read_file_at(self.base, p)

    def read_text(self, p) -> str:
        return self.read(p).decode("utf-8")

    def listdir(self, p="") -> dict:
        p = _norm(p)
        layers = [
            (self.store._vol_tree(m["id"]), m.get("whiteouts", []))
            for m in reversed(list(self.store._chain(self.base)))
        ]
        st = self._state()
        layers.append((self.upper, st["whiteouts"]))
        return _fold_listdir(layers, p)

    def walk_files(self, root=""):
        """遍历任务视图，产出全部文件路径。"""
        out = []

        def rec(rel):
            for name, kind in sorted(self.listdir(rel).items()):
                child = f"{rel}/{name}" if rel else name
                if kind == "dir":
                    rec(child)
                else:
                    out.append(child)

        rec(_norm(root))
        return out

    # ---------------- 写操作 ----------------

    def write(self, p, data):
        """创建或覆盖文件（写时复制：只写工作层，不动基础卷）。"""
        p = _norm(p)
        if isinstance(data, str):
            data = data.encode("utf-8")
        f = self.upper / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        st = self._state()
        # 同路径的精确遮盖被新写入抵消
        st["whiteouts"] = [w for w in st["whiteouts"] if w["path"] != p]
        self._save_state(st)

    def mask(self, p):
        """遮盖（删除）文件或整个目录：工作层副本直接移除，下层内容记遮盖。"""
        p = _norm(p)
        k = self.kind(p)
        if k is None:
            raise NotFoundError(f"无法遮盖，不存在: {p}")
        up = self.upper / p
        if up.is_file():
            up.unlink()
        elif up.is_dir():
            shutil.rmtree(up)
        st = self._state()
        lower_kind = self.store.kind_at(self.base, p)
        if lower_kind is not None:
            # 被新遮盖包含的旧遮盖可以清理
            st["whiteouts"] = [w for w in st["whiteouts"] if not _under(w["path"], p)]
            st["whiteouts"].append({"path": p, "kind": lower_kind})
        else:
            st["whiteouts"] = [w for w in st["whiteouts"] if w["path"] != p]
        self._save_state(st)

    def rename(self, src, dst):
        """重命名文件或目录。目录会先把合并视图物化到工作层新位置，再遮盖旧位置，
        并记入重命名日志（供合并时识别目录重命名）。"""
        src, dst = _norm(src), _norm(dst)
        k = self.kind(src)
        if k is None:
            raise NotFoundError(f"无法重命名，不存在: {src}")
        if self.exists(dst):
            raise LayerFSError(f"重命名目标已存在: {dst}")
        if k == "dir" and _under(dst, src):
            raise LayerFSError("不能把目录重命名到它自己内部")
        if k == "file":
            self.write(dst, self.read(src))
            self.mask(src)
        else:
            for rel in self.walk_files(src):
                self.write(f"{dst}/{rel[len(src) + 1:]}", self.read(rel))
            self.mask(src)
        st = self._state()
        st["renames"].append({"src": src, "dst": dst, "kind": k})
        self._save_state(st)

    # ---------------- 增量 ----------------

    def _delta(self):
        """任务相对其 base 的净增量：工作层文件（含哈希）+ 遮盖表 + 有效重命名。"""
        files = {}
        up = self.upper
        if up.exists():
            for f in sorted(up.rglob("*")):
                if f.is_file():
                    files[f.relative_to(up).as_posix()] = _sha256_file(f)
        st = self._state()
        return {
            "files": files,
            "whiteouts": list(st["whiteouts"]),
            "renames": _effective_renames(st["renames"], st["whiteouts"]),
        }

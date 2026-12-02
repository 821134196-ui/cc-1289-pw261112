"""layerfs 测试套件。

运行：python3 -m unittest discover -s tests -v
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from layerfs import (
    ConflictError,
    InjectedFault,
    NotFoundError,
    Store,
)


def make_store(tc):
    """新建存储并发布一个项目骨架基础卷 V1。"""
    root = tempfile.mkdtemp(prefix="layerfs-test-")
    tc.addCleanup(shutil.rmtree, root, True)
    store = Store(root)
    seed = store.create_task("seed")
    seed.write("README.md", "readme v1\n")
    seed.write("src/app.py", "print('app v1')\n")
    seed.write("docs/guide.md", "guide v1\n")
    seed.write("docs/api.md", "api v1\n")
    seed.write("CHANGELOG.md", "changelog v1\n")
    v1 = store.publish(seed.id, message="V1: 项目骨架")
    return store, v1


def snap_task(task):
    """任务视图全量快照：{路径: 内容}。"""
    return {p: task.read(p) for p in task.walk_files()}


def snap_volume(store, vid):
    """卷视图全量快照。"""

    def rec(rel, out):
        for name, kind in store.listdir_at(vid, rel).items():
            child = f"{rel}/{name}" if rel else name
            if kind == "dir":
                rec(child, out)
            else:
                out[child] = store.read_file_at(vid, child)

    out = {}
    rec("", out)
    return out


class TaskLayerTest(unittest.TestCase):
    """工作层基本语义：创建、遮盖、重命名。"""

    def setUp(self):
        self.store, self.v1 = make_store(self)

    def test_create_mask_rename(self):
        t = self.store.create_task("t1")
        # 创建：只落在工作层，基础卷不变
        t.write("a.txt", "A\n")
        self.assertEqual(t.read("a.txt"), b"A\n")
        self.assertIsNone(self.store.kind_at(self.v1, "a.txt"))

        # 遮盖文件：视图里消失，基础卷里还在
        t.mask("README.md")
        self.assertFalse(t.exists("README.md"))
        self.assertEqual(self.store.read_file_at(self.v1, "README.md"), b"readme v1\n")

        # 重新写入抵消遮盖
        t.write("README.md", "readme rewritten\n")
        self.assertEqual(t.read("README.md"), b"readme rewritten\n")

        # 遮盖目录：整个子树从视图消失
        t.mask("docs")
        self.assertFalse(t.exists("docs"))
        self.assertFalse(t.exists("docs/guide.md"))
        self.assertEqual(t.listdir("docs"), {})
        # 遮盖后在原目录写新文件：只见新文件，旧文件仍被遮盖
        t.write("docs/new.md", "new\n")
        self.assertEqual(t.listdir("docs"), {"new.md": "file"})
        self.assertFalse(t.exists("docs/guide.md"))

        # 重命名文件
        t.rename("src/app.py", "src/main.py")
        self.assertEqual(t.read("src/main.py"), b"print('app v1')\n")
        self.assertFalse(t.exists("src/app.py"))
        self.assertEqual(self.store.read_file_at(self.v1, "src/app.py"), b"print('app v1')\n")

    def test_rename_directory(self):
        t = self.store.create_task("t1")
        t.write("docs/extra.md", "extra\n")  # 工作层新文件也随目录一起搬
        t.rename("docs", "handbook")
        self.assertEqual(t.read("handbook/guide.md"), b"guide v1\n")
        self.assertEqual(t.read("handbook/api.md"), b"api v1\n")
        self.assertEqual(t.read("handbook/extra.md"), b"extra\n")
        self.assertFalse(t.exists("docs"))
        # 基础卷不受影响
        self.assertEqual(self.store.read_file_at(self.v1, "docs/guide.md"), b"guide v1\n")

    def test_two_tasks_isolated(self):
        t1 = self.store.create_task("t1")
        t2 = self.store.create_task("t2")
        t1.write("only-t1.txt", "1\n")
        t2.mask("README.md")
        t2.write("only-t2.txt", "2\n")
        # 互不可见对方的改动
        self.assertFalse(t2.exists("only-t1.txt"))
        self.assertFalse(t1.exists("only-t2.txt"))
        self.assertTrue(t1.exists("README.md"))
        self.assertFalse(t2.exists("README.md"))


class PublishTest(unittest.TestCase):
    """发布：部分发布、重定基、视图保持。"""

    def setUp(self):
        self.store, self.v1 = make_store(self)

    def test_partial_publish(self):
        t = self.store.create_task("t")
        t.write("src/new.py", "new module\n")
        t.write("docs/draft.md", "draft\n")
        t.mask("CHANGELOG.md")
        v2 = self.store.publish(t.id, paths=["src"], message="只发布 src/")
        self.assertIsNotNone(v2)
        # 新基础卷只包含 src/ 下的变更
        self.assertEqual(self.store.read_file_at(v2, "src/new.py"), b"new module\n")
        self.assertIsNone(self.store.kind_at(v2, "docs/draft.md"))
        self.assertEqual(self.store.read_file_at(v2, "CHANGELOG.md"), b"changelog v1\n")
        # 未发布的部分仍留在任务工作层
        self.assertEqual(t.read("docs/draft.md"), b"draft\n")
        self.assertFalse(t.exists("CHANGELOG.md"))
        self.assertEqual(t.base, v2)

    def test_full_publish_preserves_view(self):
        t = self.store.create_task("t")
        t.write("src/new.py", "new\n")
        t.mask("CHANGELOG.md")
        t.rename("docs", "handbook")
        t.write("README.md", "readme v2\n")
        before = snap_task(t)
        v2 = self.store.publish(t.id, message="全量发布")
        after = snap_task(t)
        self.assertEqual(before, after)  # 发布并重定基后视图不变
        self.assertEqual(t.base, v2)
        self.assertEqual(self.store.head(), v2)
        # 工作层已清空
        self.assertEqual(list(t.upper.rglob("*")), [])

    def test_old_task_immune_to_new_base(self):
        """新基础卷不能反向改掉老任务的视图。"""
        old = self.store.create_task("old")
        watched = ["README.md", "src/app.py", "docs/guide.md", "CHANGELOG.md"]
        before = {p: old.read(p) for p in watched}

        other = self.store.create_task("other")
        other.mask("CHANGELOG.md")
        other.write("README.md", "hijacked\n")
        other.write("brand-new.txt", "new\n")
        self.store.publish(other.id, message="other 的发布")

        for p, data in before.items():
            self.assertEqual(old.read(p), data, f"{p} 被新基础卷反向修改了")
        self.assertFalse(old.exists("brand-new.txt"))
        self.assertEqual(old.base, self.v1)
        # 老版本卷本身也不可变
        self.assertEqual(self.store.read_file_at(self.v1, "README.md"), b"readme v1\n")


class MergeConflictTest(unittest.TestCase):
    """合并冲突：目录重命名 vs 同目录写入等。"""

    def setUp(self):
        self.store, self.v1 = make_store(self)

    def test_dir_rename_vs_write_conflict_and_retarget(self):
        alice = self.store.create_task("alice")
        bob = self.store.create_task("bob")
        alice.rename("docs", "handbook")
        alice.write("README.md", "readme v2 by alice\n")
        v2 = self.store.publish(alice.id, message="alice: docs/ → handbook/")

        bob.write("docs/tutorial.md", "tutorial by bob\n")  # 写在旧目录名下
        bob.write("src/app.py", "print('app v2 bob')\n")
        with self.assertRaises(ConflictError) as ctx:
            self.store.publish(bob.id, message="bob 的发布")
        conflicts = ctx.exception.conflicts
        kinds = [c.kind for c in conflicts]
        self.assertIn("dir_rename_vs_write", kinds)
        msg = str(ctx.exception)
        self.assertIn("docs", msg)
        self.assertIn("handbook", msg)

        # 跟随目录重命名后重试：写入落到新目录名下
        v3 = self.store.publish(bob.id, resolve="retarget", message="bob: 跟随重命名")
        self.assertEqual(self.store.read_file_at(v3, "handbook/tutorial.md"),
                         b"tutorial by bob\n")
        self.assertEqual(self.store.read_file_at(v3, "src/app.py"), b"print('app v2 bob')\n")
        self.assertIsNone(self.store.kind_at(v3, "docs"))
        # bob 已重定基到 V3，视图一致
        self.assertEqual(bob.read("handbook/tutorial.md"), b"tutorial by bob\n")
        self.assertFalse(bob.exists("docs"))
        self.assertEqual(set(bob.listdir("handbook")),
                         {"guide.md", "api.md", "tutorial.md"})
        # alice 的视图不被 V3 反向修改
        self.assertEqual(alice.read("handbook/guide.md"), b"guide v1\n")
        self.assertFalse(alice.exists("handbook/tutorial.md"))

    def test_both_modified_conflict_and_manual_resolve(self):
        a = self.store.create_task("a")
        b = self.store.create_task("b")
        a.write("README.md", "A 的版本\n")
        self.store.publish(a.id, message="a 改 README")
        b.write("README.md", "B 的版本\n")
        with self.assertRaises(ConflictError) as ctx:
            self.store.publish(b.id)
        self.assertIn("both_modified", [c.kind for c in ctx.exception.conflicts])
        # 手动解决：采用对方版本，再发布
        b.write("README.md", self.store.read_file_at("HEAD", "README.md"))
        v = self.store.publish(b.id, message="b 采用对方版本")
        self.assertIsNotNone(v)
        self.assertEqual(self.store.read_file_at(v, "README.md"), "A 的版本\n".encode())

    def test_delete_vs_modify_conflict(self):
        a = self.store.create_task("a")
        b = self.store.create_task("b")
        a.mask("CHANGELOG.md")
        self.store.publish(a.id, message="a 删除 CHANGELOG")
        b.write("CHANGELOG.md", "b 还在改\n")
        with self.assertRaises(ConflictError) as ctx:
            self.store.publish(b.id)
        self.assertIn("delete_vs_modify", [c.kind for c in ctx.exception.conflicts])

    def test_both_renamed_conflict(self):
        a = self.store.create_task("a")
        b = self.store.create_task("b")
        a.rename("docs", "handbook")
        self.store.publish(a.id, message="a: docs→handbook")
        b.rename("docs", "documentation")
        with self.assertRaises(ConflictError) as ctx:
            self.store.publish(b.id)
        self.assertIn("both_renamed", [c.kind for c in ctx.exception.conflicts])


class VersionReadTest(unittest.TestCase):
    """版本读取：任意历史卷可读，HEAD 别名可用。"""

    def test_version_reads(self):
        store, v1 = make_store(self)
        t = store.create_task("t")
        t.write("README.md", "readme v2\n")
        t.mask("CHANGELOG.md")
        v2 = store.publish(t.id, message="V2")

        self.assertEqual(store.read_file_at(v1, "README.md"), b"readme v1\n")
        self.assertEqual(store.read_file_at(v2, "README.md"), b"readme v2\n")
        self.assertEqual(store.kind_at(v1, "CHANGELOG.md"), "file")
        self.assertIsNone(store.kind_at(v2, "CHANGELOG.md"))
        # HEAD 别名
        self.assertEqual(store.read_file_at("HEAD", "README.md"), b"readme v2\n")
        # 版本列表按时间排列且包含两个发布
        ids = [m["id"] for m in store.versions()]
        self.assertLess(ids.index(v1), ids.index(v2))
        # 不存在的路径
        with self.assertRaises(NotFoundError):
            store.read_file_at(v2, "no/such.txt")


class CrashRecoveryTest(unittest.TestCase):
    """合并中断后的重试：故障注入 + recover。"""

    FAULT_POINTS = ["after_stage", "after_commit", "after_head", "after_task_update"]

    def test_recover_from_each_fault_point(self):
        for point in self.FAULT_POINTS:
            with self.subTest(point=point):
                store, v1 = make_store(self)
                dave = store.create_task("dave")
                dave.write("dave.txt", "dave 的成果\n")
                dave.mask("CHANGELOG.md")
                store.debug_inject_fault(point)
                with self.assertRaises(InjectedFault):
                    store.publish(dave.id, message="dave 的发布")
                # 重试：恢复未完成的发布
                store.recover()
                head = store.head()
                self.assertNotEqual(head, v1)
                self.assertEqual(store.read_file_at(head, "dave.txt"), "dave 的成果\n".encode())
                self.assertIsNone(store.kind_at(head, "CHANGELOG.md"))
                # 任务已重定基，视图正确
                self.assertEqual(dave.base, head)
                self.assertEqual(dave.read("dave.txt"), "dave 的成果\n".encode())
                self.assertFalse(dave.exists("CHANGELOG.md"))
                # 日志清理干净，无残留暂存目录
                self.assertEqual(list(store.journals_dir.glob("*.json")), [])
                self.assertEqual(list(store.volumes_dir.glob(".tmp-*")), [])
                # 重复 recover 是幂等的
                store.recover()
                self.assertEqual(store.head(), head)

    def test_reopen_auto_recovers(self):
        """重新打开 Store（相当于重新挂载）自动完成恢复。"""
        store, v1 = make_store(self)
        dave = store.create_task("dave")
        dave.write("dave.txt", "dave\n")
        store.debug_inject_fault("after_commit")
        with self.assertRaises(InjectedFault):
            store.publish(dave.id)
        store2 = Store(store.root)  # 重新打开 → 自动 recover
        self.assertEqual(store2.read_file_at("HEAD", "dave.txt"), b"dave\n")
        self.assertEqual(store2.get_task("dave").base, store2.head())

    def test_recover_remerges_when_head_moved(self):
        """崩溃期间别人抢先发布：恢复时基于新 HEAD 重新合并。"""
        store, v1 = make_store(self)
        dave = store.create_task("dave")
        dave.write("dave.txt", "dave\n")
        store.debug_inject_fault("after_stage")
        with self.assertRaises(InjectedFault):
            store.publish(dave.id)
        # 另一个任务在恢复前抢先发布成功
        erin = store.create_task("erin")
        erin.write("erin.txt", "erin\n")
        v2 = store.publish(erin.id, message="erin 抢先发布")
        self.assertEqual(store.head(), v2)
        # 恢复 dave 的发布：应重新合并到 v2 之上
        store.recover()
        head = store.head()
        self.assertNotEqual(head, v2)
        self.assertEqual(store.read_file_at(head, "dave.txt"), b"dave\n")
        self.assertEqual(store.read_file_at(head, "erin.txt"), b"erin\n")
        self.assertEqual(store._vol_meta(head)["parent"], v2)


class FlattenTest(unittest.TestCase):
    """扁平化：内容与分层链一致，读取不再逐层。"""

    def test_flatten_matches_layered(self):
        store, v1 = make_store(self)
        # 叠几层：改、遮、增、重命名
        t = store.create_task("t1")
        t.write("README.md", "readme v2\n")
        store.publish(t.id, message="L1")
        t2 = store.create_task("t2")
        t2.mask("CHANGELOG.md")
        t2.rename("docs", "handbook")
        store.publish(t2.id, message="L2")
        t3 = store.create_task("t3")
        t3.write("handbook/new.md", "new\n")
        head = store.publish(t3.id, message="L3")

        layered = snap_volume(store, head)
        flat = store.flatten(message="压实")
        self.assertEqual(store._vol_meta(flat)["kind"], "flat")
        self.assertIsNone(store._vol_meta(flat)["parent"])
        self.assertEqual(snap_volume(store, flat), layered)
        # 扁平卷成为新 HEAD，但老任务视图不变
        self.assertEqual(store.head(), flat)
        self.assertEqual(snap_volume(store, head), layered)


if __name__ == "__main__":
    unittest.main()

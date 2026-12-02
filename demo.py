#!/usr/bin/env python3
"""layerfs 端到端演示：

两个任务从同一基础卷开工 → 分别创建/遮盖/重命名 → 部分发布 →
合并冲突（目录重命名 vs 同目录写入）→ 跟随重命名重试 →
老任务视图免疫 → 版本读取 → 合并中断与恢复 → 扁平化。

运行：python3 demo.py
"""

import shutil
import tempfile

from layerfs import ConflictError, InjectedFault, Store


def show_view(store, vid, label):
    print(f"  {label} ({vid}):")
    def rec(rel, indent):
        for name, kind in store.listdir_at(vid, rel).items():
            child = f"{rel}/{name}" if rel else name
            if kind == "dir":
                print(f"    {' ' * indent}{name}/")
                rec(child, indent + 2)
            else:
                print(f"    {' ' * indent}{name}")
    rec("", 0)


def main():
    root = tempfile.mkdtemp(prefix="layerfs-demo-")
    print(f"存储目录: {root}\n")
    store = Store(root)

    print("=== 1. 初始化：发布项目骨架为基础卷 V1 ===")
    seed = store.create_task("seed")
    seed.write("README.md", "# 项目\nreadme v1\n")
    seed.write("src/app.py", "print('app v1')\n")
    seed.write("docs/guide.md", "guide v1\n")
    seed.write("docs/api.md", "api v1\n")
    seed.write("CHANGELOG.md", "changelog v1\n")
    v1 = store.publish(seed.id, message="V1: 项目骨架")
    show_view(store, v1, "V1")

    print("\n=== 2. 两个任务从同一基础卷 V1 开工 ===")
    alice = store.create_task("alice")
    bob = store.create_task("bob")
    carol = store.create_task("carol")  # 只读观察，用于验证老任务视图不被反向修改
    print(f"  alice.base = {alice.base}")
    print(f"  bob.base   = {bob.base}")
    print(f"  carol.base = {carol.base}")

    print("\n  alice：重命名 docs/ → handbook/，修改 README.md")
    alice.rename("docs", "handbook")
    alice.write("README.md", "# 项目\nreadme v2 by alice\n")
    print("  bob：在 docs/ 下新增 tutorial.md，修改 src/app.py，遮盖 CHANGELOG.md")
    bob.write("docs/tutorial.md", "tutorial by bob\n")
    bob.write("src/app.py", "print('app v2 bob')\n")
    bob.mask("CHANGELOG.md")

    print("\n=== 3. alice 先发布 → V2（HEAD 无竞争，直接落层） ===")
    v2 = store.publish(alice.id, message="alice: docs→handbook, README v2")
    show_view(store, v2, "V2")

    print("\n=== 4. bob 发布 → 三方合并，检测到冲突 ===")
    try:
        store.publish(bob.id, message="bob 的发布")
    except ConflictError as e:
        print("  发布被拒绝，冲突提示：")
        for c in e.conflicts:
            print(f"    - {c}")

    print("\n=== 5. bob 选择跟随目录重命名（resolve='retarget'）后重试 → V3 ===")
    v3 = store.publish(bob.id, resolve="retarget", message="bob: 跟随 docs→handbook")
    print(f"  bob 的 docs/tutorial.md 落到了 handbook/tutorial.md：")
    print(f"    V3 handbook/ = {sorted(store.listdir_at(v3, 'handbook'))}")
    print(f"  bob 重定基到 V3 后的视图：docs 存在？{bob.exists('docs')}，"
          f"handbook/tutorial.md = {bob.read_text('handbook/tutorial.md')!r}")

    print("\n=== 6. 新基础卷不反向修改老任务的视图 ===")
    print(f"  carol 仍基于 V1（{carol.base}）：")
    print(f"    carol 读 docs/guide.md = {carol.read_text('docs/guide.md')!r}")
    print(f"    carol 看得到 handbook/ 吗？{carol.exists('handbook')}")
    print(f"    carol 的 CHANGELOG.md 还在吗？{carol.exists('CHANGELOG.md')}")
    print(f"  alice（基于 V2）看得到 bob 的 tutorial 吗？{alice.exists('handbook/tutorial.md')}")

    print("\n=== 7. 版本读取：同一路径在不同版本中的内容 ===")
    print(f"  README.md @V1 = {store.read_text_at(v1, 'README.md')!r}")
    print(f"  README.md @V3 = {store.read_text_at(v3, 'README.md')!r}")
    print(f"  docs/guide.md @V1 = {store.read_text_at(v1, 'docs/guide.md')!r}")
    print(f"  handbook/guide.md @V3 = {store.read_text_at(v3, 'handbook/guide.md')!r}")
    print("  版本列表：")
    for m in store.versions():
        print(f"    {m['id']}  kind={m['kind']:<5} parent={m['parent']}  {m['message']}")

    print("\n=== 8. 部分发布：dave 只把 src/ 的变更发布出去 ===")
    dave = store.create_task("dave")
    dave.write("src/util.py", "def util(): pass\n")
    dave.write("notes/todo.md", "还没写完，不发布\n")
    v4 = store.publish(dave.id, paths=["src"], message="dave: 只发布 src/util.py")
    print(f"  V4 有 src/util.py？{store.kind_at(v4, 'src/util.py') == 'file'}")
    print(f"  V4 有 notes/todo.md？{store.kind_at(v4, 'notes/todo.md') == 'file'}")
    print(f"  dave 的工作层里 notes/todo.md 还在？{dave.exists('notes/todo.md')}")

    print("\n=== 9. 合并中断后的重试（故障注入） ===")
    erin = store.create_task("erin")
    erin.write("erin.txt", "erin 的成果\n")
    store.debug_inject_fault("after_commit")  # 模拟：卷已提交、HEAD 未推进时崩溃
    try:
        store.publish(erin.id, message="erin 的发布")
    except InjectedFault as e:
        print(f"  发布中途崩溃：{e}")
        print(f"  残留日志：{[p.name for p in store.journals_dir.glob('*.json')]}")
    print("  调用 recover() 重试……")
    store.recover()
    print(f"  恢复后 HEAD = {store.head()}")
    print(f"  erin.txt @HEAD = {store.read_text_at('HEAD', 'erin.txt')!r}")
    print(f"  erin 已重定基到 {erin.base}，日志残留："
          f"{[p.name for p in store.journals_dir.glob('*.json')]}")

    print("\n=== 10. 扁平化：把分层链压实成单层卷 ===")
    flat = store.flatten(message="压实全部历史")
    chain_len = len(list(store._chain(v3)))
    print(f"  压缩前 HEAD 链长 = {chain_len + 1} 层（V4→…→genesis），扁平卷 {flat} 只有 1 层")
    print(f"  内容一致？handbook/tutorial.md @flat = "
          f"{store.read_text_at(flat, 'handbook/tutorial.md')!r}")
    print(f"  逐层查找 vs 扁平化读取的开销对比，请运行：python3 bench.py")

    shutil.rmtree(root)
    print(f"\n演示结束，已清理 {root}")


if __name__ == "__main__":
    main()

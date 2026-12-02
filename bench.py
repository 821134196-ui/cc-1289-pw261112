#!/usr/bin/env python3
"""基准：逐层查找（分层链）vs 扁平化（单层卷）的读取开销对比。

场景：200 个种子文件作为基础卷，之后连续 30 个任务各自修改/新增少量文件并发布，
形成 31 层的分层链。测量：
  1. 深层文件（只在最底层存在）的随机读取延迟 —— 随链长增长
  2. 混合工作集（70% 深层 + 30% 浅层）在 31 层链 vs 扁平卷上的吞吐
  3. 目录列表（listdir 需要折叠所有层）的开销对比

运行：python3 bench.py
"""

import random
import shutil
import tempfile
import time

from layerfs import Store

SEED_FILES = 200
SEED_DIRS = 20
LAYERS = 30
READS = 400
REPEAT = 5


def build_store(root):
    store = Store(root)
    seed = store.create_task("seed")
    for i in range(SEED_FILES):
        seed.write(f"dir{i % SEED_DIRS}/file{i}.txt", f"seed-{i}-" + "x" * 200)
    store.publish(seed.id, message="seed")
    heads = [store.head()]
    for i in range(LAYERS):
        t = store.create_task(f"w{i}")
        for j in range(5):  # 每层修改 5 个老文件（制造浅层命中）
            t.write(f"dir{j}/file{j}.txt", f"mod-{i}-{j}-" + "y" * 200)
        t.write(f"new/n{i}.txt", "n" * 100)
        store.publish(t.id, message=f"layer {i}")
        heads.append(store.head())
    return store, heads


def time_reads(store, vid, paths, repeat=REPEAT):
    for p in paths[:50]:  # 预热（页缓存等）
        store.read_file_at(vid, p)
    best = float("inf")
    for _ in range(repeat):
        t0 = time.perf_counter()
        for p in paths:
            store.read_file_at(vid, p)
        best = min(best, time.perf_counter() - t0)
    return best / len(paths)


def time_listdir(store, vid, repeat=REPEAT):
    store.listdir_at(vid, "dir0")
    best = float("inf")
    for _ in range(repeat):
        t0 = time.perf_counter()
        for _ in range(50):
            store.listdir_at(vid, "dir0")
        best = min(best, time.perf_counter() - t0)
    return best / 50


def main():
    root = tempfile.mkdtemp(prefix="layerfs-bench-")
    try:
        store, heads = build_store(root)
        rng = random.Random(7)
        # 深层路径：只在种子卷里存在（i>=5 的文件从未被任何层修改）
        deep_paths = [f"dir{i % SEED_DIRS}/file{i}.txt" for i in range(5, SEED_FILES)]
        # 混合工作集：70% 深层 + 30% 浅层（最近被修改/新增的）
        shallow_paths = [f"dir{j}/file{j}.txt" for j in range(5)] + \
                        [f"new/n{i}.txt" for i in range(LAYERS - 5, LAYERS)]
        mixed = ([rng.choice(deep_paths) for _ in range(int(READS * 0.7))] +
                 [rng.choice(shallow_paths) for _ in range(int(READS * 0.3))])
        rng.shuffle(mixed)

        print(f"分层链深度: {len(heads)} 层（含种子卷与 genesis），"
              f"文件总数 ≈ {SEED_FILES + LAYERS}\n")

        print("## 1. 深层文件随机读取延迟 vs 链长")
        print("| 链长（层） | 每次读取 |")
        print("|---:|---:|")
        sample_idx = [0, 5, 10, 15, 20, 25, 30]
        deep_sample = [rng.choice(deep_paths) for _ in range(200)]
        for idx in sample_idx:
            per_op = time_reads(store, heads[idx], deep_sample)
            print(f"| {idx + 2} | {per_op * 1e6:8.1f} µs |")

        head = heads[-1]
        flat = store.flatten(message="bench flatten")
        print("\n## 2. 混合工作集（70% 深层 + 30% 浅层），31 层链 vs 扁平卷")
        print("| 读取方式 | 每次读取 | 相对 |")
        print("|---|---:|---:|")
        layered = time_reads(store, head, mixed)
        flattened = time_reads(store, flat, mixed)
        print(f"| 逐层查找（{len(heads) + 1} 层链） | {layered * 1e6:8.1f} µs | {layered / flattened:5.1f}x |")
        print(f"| 扁平化（单层卷）       | {flattened * 1e6:8.1f} µs |  1.0x |")

        print("\n## 3. 目录列表 dir0/（逐层折叠 vs 单层）")
        print("| 读取方式 | 每次列表 | 相对 |")
        print("|---|---:|---:|")
        ld_layered = time_listdir(store, head)
        ld_flat = time_listdir(store, flat)
        print(f"| 逐层折叠 | {ld_layered * 1e6:8.1f} µs | {ld_layered / ld_flat:5.1f}x |")
        print(f"| 扁平卷   | {ld_flat * 1e6:8.1f} µs |  1.0x |")

        print("\n结论：逐层查找的读放大 ≈ O(链长)，扁平化把读取压回 O(1)；"
              "代价是 flatten 需要一次全量物化（空间换时间）。")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()

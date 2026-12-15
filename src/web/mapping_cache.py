"""项目↔群映射表的进程内缓存（/mappings、/groups 页面与对应接口用）。

这两个页面每次请求都同步拉一次 Google Sheets（``MappingRepo.load_all`` =
open + worksheet + get_all_values = 3 次 API 往返），实测 1.3 秒。映射表是
低频改动的数据，没必要每次都拉。

策略：读永不阻塞（stale-while-revalidate）
------------------------------------------
1. **有缓存就直接给** —— 打开页面立刻返回内存里那份；旧了就顺手在后台起一次
   回源，下次打开就是新的，页面不等也不报错。
2. **后台周期刷新** —— 每 ``ttl_seconds``（默认 30s）回源一次，所以「有人直接改
   Google Sheets」这条没有失效信号的路，最多 30s + 一次拉取后自动跟上。
3. **写操作立刻回源** —— 写映射的路由写完 sheet 后 ``await refresh_mappings(app)``，
   在**写请求里**就把缓存换成最新值，于是「改完立刻打开」看到的是新数据且不用等。
   代价是保存动作本身多花一次拉取（~1.3s），换来打开页面永远不卡。
4. **冷启动** —— 进程刚起来还没数据时第一次读必须等回源；lifespan 会先预热。

禁用：环境变量 ``CHECKGPROBOT_MAPPING_CACHE_TTL=0`` 整个关掉，行为回到改动前
（每次都拉 1.3s）。这个开关一直保留，出问题可以立刻退回。

只缓存整表读取（``load_all`` / ``load_all_grouped``）。按单个 project_id / chat_id
查的地方（新增前查重、修改前查存在、删除后回读、test-send 发送前取数）一律不缓存——
它们要么是写操作的前置校验，要么直接影响发消息，宁可慢一点也不能拿旧数据。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

# 默认 30s：后台改动立刻回源；直接改 Sheets 最多 30s + 一次拉取后生效。
DEFAULT_TTL_SECONDS = 30.0

# 允许缓存的整表读取方法名（都必须在 MappingRepo 上存在且同步）。
_CACHED_METHODS = frozenset({"load_all", "load_all_grouped"})


def _ttl_from_env() -> float:
    raw = (os.environ.get("CHECKGPROBOT_MAPPING_CACHE_TTL") or "").strip()
    if not raw:
        return DEFAULT_TTL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TTL_SECONDS
    return value if value >= 0 else DEFAULT_TTL_SECONDS


class MappingCache:
    """整表映射读取的缓存。进程内单实例，挂在 ``app.state.mapping_cache``。

    uvicorn 单进程单事件循环，读写都在同一个 loop 线程上；真正的 gspread 调用走
    ``asyncio.to_thread``，所以除了「同一时刻只允许一个回源」的那个锁之外不需要别的锁。

    ``_generation`` 用来防「写之前的回源覆盖写之后的结果」：每次写操作都会 +1，
    回源开始时记下当时的值，回来发现变了就丢弃本次结果（不写回缓存）。
    """

    def __init__(self, ttl_seconds: Optional[float] = None) -> None:
        self.ttl_seconds = _ttl_from_env() if ttl_seconds is None else float(ttl_seconds)
        # name -> (值, 取回时刻)
        self._entries: dict[str, tuple[Any, float]] = {}
        # name -> 回源用的同步 loader（start() 注册，或第一次 load() 时记下）
        self._loaders: dict[str, Callable[[], Any]] = {}
        # name -> 正在跑的回源任务（同一 name 同时只有一个）
        self._tasks: dict[str, asyncio.Task] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # 真正被路由读过的 name —— 后台周期只刷新用过的，避免无谓的 Sheets 流量
        self._used: set[str] = set()
        self._generation = 0
        self._loop_task: Optional[asyncio.Task] = None

    # ---------- 开关 ----------

    @property
    def enabled(self) -> bool:
        return self.ttl_seconds > 0

    # ---------- 失效 / 回源 ----------

    def invalidate(self) -> None:
        """硬失效：清空缓存。下一次读没有数据可用，会阻塞等一次回源。

        只在「写后回源失败」的兜底路径上用；正常写操作走 :meth:`refresh_now`。
        """
        self._generation += 1
        self._entries.clear()

    def _lock(self, name: str) -> asyncio.Lock:
        lock = self._locks.get(name)
        if lock is None:
            lock = self._locks[name] = asyncio.Lock()
        return lock

    async def _fetch(self, name: str, loader: Callable[[], Any]) -> Any:
        """回源一次并写回缓存。失败会把这条缓存摘掉（下次读重新回源）并抛出。"""
        async with self._lock(name):
            gen = self._generation
            try:
                value = await asyncio.to_thread(loader)
            except Exception:
                # 拉不到就当这条缓存不存在：宁可下次读多花 1.3s，也不能拿旧数据冒充新数据。
                self._entries.pop(name, None)
                raise
            if gen == self._generation:
                self._entries[name] = (value, time.monotonic())
            return value

    def _start_background(self, name: str, loader: Callable[[], Any]) -> asyncio.Task:
        task = self._tasks.get(name)
        if task is not None and not task.done():
            return task
        task = asyncio.create_task(self._fetch(name, loader))
        task.add_done_callback(_log_task_failure)
        self._tasks[name] = task
        return task

    async def refresh_now(self) -> None:
        """写完映射之后调用：立刻回源，把缓存换成最新值。

        并发回源所有已有缓存项（两个整表读取各一次，gather 起来约等于一次拉取的时间）。
        **永不抛异常**：某一条拉失败就把那条摘掉，交给下一次读去回源。
        """
        self._generation += 1
        names = [n for n in self._loaders if n in self._entries]
        if not names:
            return
        results = await asyncio.gather(
            *(self._fetch(n, self._loaders[n]) for n in names),
            return_exceptions=True,
        )
        for name, result in zip(names, results):
            if isinstance(result, BaseException):
                log.warning("mapping cache: 写后回源失败 %s: %s", name, result)

    # ---------- 读 ----------

    def _stale(self, name: str) -> bool:
        entry = self._entries.get(name)
        if entry is None:
            return True
        return (time.monotonic() - entry[1]) >= self.ttl_seconds

    async def load(self, name: str, loader: Callable[[], Any]) -> Any:
        """读 ``name``（``load_all`` / ``load_all_grouped``）。

        有缓存 → 立刻返回（旧的就在后台刷新的同时返回）；没有缓存 → 等一次回源。
        ``loader`` 必须是 MappingRepo 上对应的同步方法。
        """
        if name not in _CACHED_METHODS:
            raise ValueError(f"not a cacheable mapping read: {name}")
        self._loaders[name] = loader
        self._used.add(name)
        entry = self._entries.get(name)
        if entry is not None:
            if self._stale(name):
                # 不 await：页面不等它，下次打开就是新数据。
                self._start_background(name, loader)
            return entry[0]
        # 冷启动：没有任何可用数据，只能等。shield 住，页面断开也不影响这次回源。
        return await asyncio.shield(self._start_background(name, loader))

    # ---------- 生命周期 ----------

    async def start(self, loaders: dict[str, Callable[[], Any]]) -> None:
        """lifespan 里调用：注册 loader、预热一次、起后台刷新循环。

        预热失败（Sheets 暂时连不上）只记日志，不影响启动——页面第一次打开时会再回源。
        """
        if not self.enabled:
            return
        for name, loader in loaders.items():
            if name in _CACHED_METHODS:
                self._loaders[name] = loader
        # 两个整表读取并发预热（约等于一次拉取的时间），别把启动拖长。
        names = list(self._loaders)
        results = await asyncio.gather(
            *(self._fetch(n, self._loaders[n]) for n in names),
            return_exceptions=True,
        )
        for name, result in zip(names, results):
            if isinstance(result, BaseException):
                log.warning("mapping cache: 预热失败 %s: %s", name, result)
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._periodic())

    async def _periodic(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.ttl_seconds)
                for name, loader in list(self._loaders.items()):
                    if name in self._used and name in self._entries:
                        self._start_background(name, loader)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("mapping cache: 后台刷新循环出错（继续跑）")

    async def stop(self) -> None:
        if self._loop_task is None:
            return
        self._loop_task.cancel()
        try:
            await self._loop_task
        except BaseException:  # noqa: BLE001 —— 关闭期的取消/异常都吞掉
            pass
        self._loop_task = None


def _log_task_failure(task: asyncio.Task) -> None:
    """后台回源失败只记日志；同时把异常标记为已取，避免控制台刷警告。"""
    if not task.cancelled() and (exc := task.exception()) is not None:
        log.warning("mapping cache: 后台回源失败: %s", exc)


async def load_mappings(app, mapping_repo, name: str = "load_all") -> Any:
    """路由层统一入口：读映射整表，优先走缓存。

    没挂 ``app.state.mapping_cache``（或 TTL 设成 0 禁用）时退回原来的
    ``asyncio.to_thread(mapping_repo.<name>)``，行为与改动前完全一致。
    """
    cache = getattr(app.state, "mapping_cache", None)
    if cache is not None and cache.enabled:
        return await cache.load(name, getattr(mapping_repo, name))
    return await asyncio.to_thread(getattr(mapping_repo, name))


async def refresh_mappings(app) -> None:
    """写完映射表之后调用：立刻回源换掉缓存，保证「改完打开就是新的，而且不用等」。

    路由里**每一处**写映射的地方（新增/修改/删除映射、群组 CRUD、改项目编号、
    新建项目带映射）都要 ``await`` 它；漏一处就会出现「改了不生效」。
    回源失败不抛（不能因为缓存拖垮写操作），只把缓存摘掉交给下一次读。
    """
    cache = getattr(app.state, "mapping_cache", None)
    if cache is None or not cache.enabled:
        return
    try:
        await cache.refresh_now()
    except Exception:  # noqa: BLE001
        log.exception("mapping cache: 写后回源异常，改为硬失效")
        cache.invalidate()

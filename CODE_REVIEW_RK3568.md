# RK3568 / Linux 真机复检报告

**对象**：`s2hwctl`（S2 硬件控制台）源码，版本 0.0.7.57 + 2026-12-10 未打包改动
**目标环境**：RK3568（4×Cortex-A55，aarch64）上的 fnOS / Debian 系 Linux
**方法**：静态审查 + 在开发机上实测可量化的部分（gzip 耗时、线程/连接策略、sysfs 发现逻辑）
**结论**：代码本身是照 Linux 写的，没有 Windows 残留；但**有 3 处问题只在真机上才会咬人**，其中 1 处可被局域网未鉴权放大成 CPU 压力，2 处会在长期运行后泄漏资源。

> 第一~五章为审查原文（审查阶段未改任何代码）；R1–R7 的修复实现与回归结果见**第六、七章**。

---

## 一、问题清单

### R1. 登录页每次请求都重新 gzip 1MB（中危｜性能 / 可被放大）

**位置**：`app/server/server.py:5883-5891`（`_send_login_html`）

```python
accept = self.headers.get("Accept-Encoding", "").lower()
use_gzip = "gzip" in accept and len(html) > 1024
body = gzip.compress(html, 6) if use_gzip else html      # ← 每次请求都压一遍
```

**代码事实**
- 桌面登录页是内联 three.js 的单文件，约 **1,043,731 B**，level 6 压缩后约 471 KB。
- 开发机（x86）实测：1 MB 真实 JS/HTML 文本 `gzip.compress(level=6)` **约 39~60 ms/次**。
- Cortex-A55 单核在 zlib 上通常比桌面核心慢 **4~6 倍**，即真机约 **150~350 ms CPU/次**。
- `/login` 是**免鉴权**入口（`do_GET` 只过 `_lan_denied`），且**没有频控**。

**为什么只在真机暴露**
Windows 开发机上 40 ms 无感；A55 上 200 ms 是实打实的四分之一个核。局域网内 20 个并发请求就能占满一个核心，而这几行代码跑的是"渲染登录页"这种零成本操作。

**影响**
- 局域网内任意主机 `for i in $(seq 50); do curl -H 'Accept-Encoding: gzip' .../login & done` 即可让设备 CPU 长时间满载，连带影响守护进程的 4 秒调速周期。
- 正常场景也浪费：登录页内容是**常量**，压一次就够。

**修法（已有现成范式）**
同一个文件第 55-64 行已经给 7 个静态资源做了启动时预压缩（`GZIP_STATIC`），登录页漏了。给 `_send_login_html` 加一层缓存即可：

```python
@functools.lru_cache(maxsize=4)
def _gzip_html(html):
    return gzip.compress(html, 6)
```

桌面页是 `co_consts` 里的常量、手机页由 `_mobile_login_html()` 返回，两份都会被缓存住，内存代价 < 1 MB，首次之后的压缩成本降为 0。

---

### R2. pty 会话没有 `try/finally`，一次异常就泄漏 fd + 僵尸进程（中危｜资源泄漏）

**位置**：`app/server/server.py:937-996`（`_pty_run`）

```python
pid, fd = pty.fork()
...
while True:
    try:
        r, _, _ = select.select([fd], [], [], 0.2)   # ← fd ≥ 1024 时抛 ValueError
    except OSError:
        break
    ...
try:
    _, status = os.waitpid(pid, 0)      # ← 只有正常跳出循环才会执行
    ...
try:
    os.close(fd)                        # ← 同上
```

**代码事实**
- Linux 的 `select()` 受 `FD_SETSIZE`（1024）限制，**fd ≥ 1024 时 Python 抛的是 `ValueError`，不是 `OSError`**，现有 `except OSError` 兜不住。
- 异常会一路冒到 `start_job.run()` 的 `except Exception`：任务被标记完成，但 `os.waitpid` 与 `os.close(fd)` 都被跳过 → **子进程变僵尸、pty fd 永久泄漏**，`JOBS[job]["fd"]` 也还指着那个 fd。
- 泄漏是单向的：每失败一次少一个 fd，最终整个服务 `EMFILE`，所有接口 500。

**为什么只在真机暴露**
- Windows 上 `select` 对 fd 无此限制，测试又全部 mock 了 `_pty_run`（见 R4），所以这条路径在开发机上从未真正跑过。
- fd 能到 1024 需要同时有大量连接：`ThreadingHTTPServer` **没有并发上限**（见 R6），局域网压测即可堆到上千连接；同时 `RLIMIT_NOFILE` 若是 1024（systemd 默认），则会先撞 `EMFILE`。

**修法**
1. 用 `select.poll()` 或 `selectors.DefaultSelector`（Linux 下走 epoll，无 fd 上限），或至少把 `except OSError` 改成 `except (OSError, ValueError)`。
2. 把「读循环 + waitpid + close」整体包进 `try/finally`，保证异常路径也回收子进程和 fd。

---

### R3. `pty.fork()` 之后才在子进程里调 `pwd.getpwnam()`（中危｜低概率死锁）

**位置**：`app/server/server.py:915-934`（`_prepare_script_child`），在 `_pty_run:939` 的 `pid == 0` 分支里执行

```python
pid, fd = pty.fork()
if pid == 0:                       # ← 已经在 fork 出来的子进程里
    try:
        _prepare_script_child(cwd, sudo)   # ← 里面 pwd.getpwnam() 会读 /etc/passwd、malloc
```

**代码事实**
- `pty.fork()` 就是 `os.fork()`。服务进程是多线程的（每个请求一个线程）。
- fork 后子进程只保留调用线程，**其它线程持有的 glibc 锁（malloc arena、NSS）会被原样复制成"永远锁不上"的状态**。
- 子进程里 `pwd.getpwnam()` 走 NSS（可能读文件、可能走 `libnss_systemd`），需要 malloc → 一旦撞上被复制过来的锁，子进程**永久挂住**：不 exec、不退出，任务永远 running，pty fd 不释放。
- Python 3.12+ 对这种用法会打 `DeprecationWarning: This process is multi-threaded, use of fork() may lead to deadlocks in the child`。

**为什么只在真机暴露**
Windows 上 `pty`/`pwd` 是测试桩，这条路径根本没执行；且开发机不会长期挂着几十个线程跑脚本。

**影响**
概率低但后果不可恢复（任务卡死 + 线程 + fd 全占住），而且只在高并发 + 长时间运行的设备上才会遇到。

**修法**
把身份解析挪到 fork **之前**，子进程里只留 `setgroups/setgid/setuid/chdir/execv` 这类 syscall：

```python
drop = None
if _sudo_requires_drop(sudo) and os.geteuid() == 0:
    pw = pwd.getpwnam(s2gate.GATE_USER)     # 在父进程里解析
    if pw.pw_uid == 0 or pw.pw_gid == 0:
        raise RuntimeError(...)             # fail closed
    drop = (pw.pw_uid, pw.pw_gid, pw.pw_dir, pw.pw_name)
pid, fd = pty.fork()
```

`_prepare_script_child(cwd, sudo, drop=None)` 加一个可选参数即可，现有 5 个降权用例（`tests/test_script_access.py:216-292`）在 `drop is None` 时行为不变，不用改。

---

### R4. 真实 pty 路径零测试覆盖（中危｜工程风险）

**位置**：`tests/test_script_access.py:67`

```python
cls.s._pty_run = Mock(return_value=0)      # 所有脚本用例都把 pty 执行整体替换掉了
```

**代码事实**
- 全部 16 个脚本用例都 mock 了 `_pty_run`，只验证路由、鉴权、sudo 参数传递。
- `_prepare_script_child` 本身有 5 个直接单测（降权顺序、fail-closed），但**真正跑在真机上的那 60 行**（fork / setsid / termios / select / waitpid）**没有任何自动化覆盖**。
- R2、R3 都在这段里，也正因为如此，它们在 Windows 开发机上一直没被发现。

**影响**
升级 fnOS 内核、换 Python 版本、改 DTB 之后，这段代码没有任何回归保护；出问题只能靠用户在页面上看到"脚本卡住"。

**建议**
加一个 Linux-only 的用例（`@unittest.skipUnless(sys.platform.startswith("linux"))`）：
跑 `/bin/sh -c 'echo hi; exit 3'`，断言输出含 `hi`、退出码 3、fd 已关闭；再跑一个 `sleep 60` 并置 `killed`，断言 2 秒内结束且 `os.kill(pid, 0)` 抛 `ProcessLookupError`（无僵尸）。

---

### R5. `/login` 无频控，且每请求起一个线程（低危｜可被放大）→ **已修**

**位置**：`app/server/server.py:1276`；`1137-1140`（频控只作用于登录**提交**）

```python
threading.Thread(target=warm, daemon=True).start()    # 每个 /login 都起线程
```

`_BOOT_BUSY` 已经保证**采集**只跑一轮，但线程照建。局域网压 `/login` 时会产生大量短命线程，在 A55 上是可观的调度开销；与 R1 叠加更明显。

**修法**：起线程前先看 `hwctl._BOOT_BUSY` / 距上次采集时间，命中就直接返回；或对 `/login` 按 IP 做 1 次/秒 的令牌桶。

---

### R6. `ThreadingHTTPServer` 无并发上限，backlog 仅 5（低危）→ **已修**

**事实**：`daemon_threads = True`（Python 默认），`request_queue_size = 5`，没有信号量。
**影响**：每个连接一个线程（默认栈 8 MB 虚拟内存），几百个并发连接在 4 GB 设备上是可观的；backlog 5 在突发时会丢连接。与 R2 叠加会加快 fd 耗尽。
**修法**：给 `ThreadingHTTPServer` 套一层 `threading.Semaphore(64)` 的 `process_request`，或改用固定大小的线程池；`request_queue_size` 提到 64。

---

### R7. systemd 单元没有任何资源限制（低危，与 R2 联动）→ **已修**

**位置**：`app/agent/s2hw-daemon.service`、`app/agent/s2hw-agent.service`

只设了 `Restart=always`，没有 `LimitNOFILE`、`MemoryMax`、`TasksMax`。
**影响**：R2 的 fd 泄漏没有上限兜底；`RLIMIT_NOFILE` 取系统默认（常见 1024），泄漏几十次就会让服务端 `EMFILE`。
**建议**：给服务端与守护显式写 `LimitNOFILE=8192`，守护再加 `MemoryMax=256M`。注意服务端是 `main` 用 `setsid nohup` 起的，不受单元限制，需要在 `main` 里 `ulimit -n` 或在启动前设好。

---

### R8. 两处已知项，本轮未修（低危）

- `hwctl.py:2998` / `3025`：`sh("%s %s" % (_q, a))` 里子命令 `a` 未 quote（审计 M3）。实际取值来自补丁模块自己的 manifest，写入需要已鉴权的 root 级操作，风险有限，但不是零。
- `s2hw-agent.py`：监听 `127.0.0.1:8899`、以 root 执行 `hwctl.dispatch`，**无任何鉴权**（审计 L4）。本机任意进程可调用；fnOS 上本地 shell 用户有限，但这不是可以长期留着的设计。

---

## 二、已核对、确认没问题的部分

| 项 | 结论 |
|---|---|
| Python 版本兼容 | 全仓库 `ast.parse` 通过，无 `match`/`X \| Y`/`removeprefix` 等 3.10+ 语法；`os.waitstatus_to_exitcode` 有 `hasattr` 兜底 → 3.9/3.11 都能跑 |
| 降权顺序 | `setgroups([]) → setgid → setuid` 顺序正确；uid/gid 为 0 时 `RuntimeError` fail-closed；`getpwnam` 失败同样 fail-closed |
| RK3568 sysfs 发现 | 守护按 `cooling_device*/type == pwm-fan`、`thermal_zone*/type` 匹配 `cpu/soc` 发现节点，不写死编号；注释里已对齐新 DTB 的 `cooling-levels 0/76/128/178/224/255` |
| 2 秒轮询开销 | `service_active` 走 `_state_cached`（TTL 8s + stale-while-revalidate），**不会每次轮询 spawn systemctl**；`read_fan_status` 有守护快照时不重复探测硬盘 |
| `_body()` / 上传 | 按 `Content-Length` 精确读，短读、超大、非 dict 都有兜底；Linux 上 `os.read` 的 `EIO`（子进程退出）在 `_pty_run` 里被 `except OSError` 正确吞掉 |
| 上一轮的 `_drain_body` | 在 Linux 上同样成立（Linux 通常发 FIN 不发 RST，但少一次内核缓冲残留没坏处）；`settimeout(0.3)` 的封顶逻辑与平台无关 |
| 路径安全 | `realpath + commonpath` 判越界、`shlex.quote` 处理含空格/中文路径，Linux 下语义正确 |

---

## 三、在设备上怎么验证（建议按顺序做）

```bash
# 1) 运行时版本与 fd 上限
python3 -V
cat /proc/$(pidof -x python3 | awk '{print $1}')/limits | grep -i 'open files'

# 2) 温度/风扇节点是否符合预期（RK3568）
ls /sys/class/thermal/thermal_zone*/type && cat /sys/class/thermal/thermal_zone*/temp
ls /sys/class/thermal/cooling_device*/type

# 3) R1：登录页压缩开销（并发 30 个请求，看 CPU）
for i in $(seq 30); do curl -s -H 'Accept-Encoding: gzip' -o /dev/null http://127.0.0.1:18899/login & done; wait
top -b -n1 | head -12

# 4) R2/R3：脚本终止是否留孤儿
#    在页面里跑一个 `sleep 300 &` 的脚本，再点终止，然后：
ps -ef | grep -c '[s]leep 300'
ls -l /proc/$(pidof -x python3 | awk '{print $1}')/fd | wc -l   # 反复几次看是否单调增长

# 5) R4：真实 pty 路径
#    跑一个 `read -p "输入: " x; echo "got=$x"` 的脚本，在网页输入框回一句，看是否能拿到 got=
```

---

## 四、未验证 / 无法在开发机确认

1. fnOS 实际 Python 版本（决定 `fork` 是否打 DeprecationWarning）。
2. 服务端进程的 `RLIMIT_NOFILE`（决定 R2 是"先撞 EMFILE"还是"select 抛 ValueError"）。
3. 真机 DTB 的 `cooling-levels` 与 `thermal_zone` 命名（代码按标准节点发现，但具体映射只能上机看）。
4. `hdparm` / `smartctl` 在 S2 上的实际耗时（影响 2 秒轮询的 CPU 占用）。
5. 局域网并发下的线程数与内存曲线（R5/R6 的实际量级）。
6. 内置 shell 脚本（`20-开关机声光特效.sh`、`S2自愈包-*.run`、`s2-power-schedule.sh`）只做了危险模式扫描，未逐行审。

---

## 五、建议的修复顺序

1. **R1**（gzip 缓存）—— 改动 5 行，收益最大，直接消掉一个免鉴权的 CPU 放大面。
2. **R2**（try/finally + poll）—— 改动集中在一个函数，消掉 fd/僵尸泄漏。
3. **R3**（fork 前解析身份）—— 改动小，且不动现有测试。
4. **R4**（补 Linux-only pty 用例）—— 让 R2/R3 有回归保护。
5. R5/R6/R7 可以一起做，属于容量与兜底。
6. R8 随模块相关改动一并处理。

---

## 六、修复记录（2026-12-10，R1 → R2 → R3 → R4 已修）

按用户指令顺序修完前四项。**未打包、未推真机**，版本仍是 `0.0.7.57`。

### R1 已修：登录页 gzip 结果缓存

`s2hwctl/app/server/server.py:22` 新增 `import functools`，`:66-74` 新增：

```python
@functools.lru_cache(maxsize=2)
def _gzip_login_html(html):
    """桌面页 + 手机页各一份，压一次缓存住。"""
    return gzip.compress(html, 6)
```

`:5998` 改为 `body = _gzip_login_html(html) if use_gzip else html`。

- `maxsize=2` 正好覆盖「桌面 3D 页」与「手机密码页」两种常量，内存代价 < 1 MB。
- 手机页由 `_mobile_login_html()` 返回，若实现变了返回新字符串对象，`lru_cache` 按值/身份会自然失效重压，不会拿到脏缓存。
- 效果：`/login` 首次之后压缩成本归零，免鉴权入口的 CPU 放大面消失。

### R2 已修：pty 读循环改 `try/finally` + `select.poll`

`s2hwctl/app/server/server.py` 重写 `_pty_run`（`:1041-1100`）并拆出三个辅助函数：

| 函数 | 作用 |
|---|---|
| `_make_waiter(fd)` `:991` | 优先 `select.poll()`（Linux 走 epoll，**无 FD_SETSIZE 上限**）；无 `poll` 的平台退回 `select.select`，且 `except (OSError, ValueError)` 两个都兜住 |
| `_kill_group(pid)` `:973` | `os.killpg(os.getpgid(pid), SIGKILL)`，失败再退 `os.kill(pid, ...)` |
| `_reap_child(pid)` `:1012` | `waitpid(WNOHANG)` 轮询 20×50ms，仍未退就先 `killpg` 再阻塞收尸，**绝不无限阻塞** |

`_pty_run` 的读循环整体包进 `try/finally`，`finally` 里无条件 `_reap_child(pid)` + `os.close(fd)` + 清 `JOBS[job]["fd"]`。原 `except OSError` 兜不住 `ValueError` 的路径已不存在。

### R3 已修：身份解析挪到 fork 之前

新增 `_resolve_drop(sudo)` `:960`，在 `pty.fork()` **之前**调用（`_pty_run:1044`）：

```python
try:
    drop = _resolve_drop(sudo)          # 必须在 fork 之前
except Exception as e:
    ... 写入 [脚本启动失败] ... ; return 127
pid, fd = pty.fork()
```

`_prepare_script_child(cwd, sudo, drop=None)` `:928` 改为接受 `drop`；`drop is None` 时保留旧行为（自解析），所以子进程里只剩 `setgroups/setgid/setuid/chdir/execv` 这类 syscall，不再 malloc / 走 NSS。uid 或 gid 为 0 时仍 `RuntimeError` fail-closed。

### R4 已修：真实 pty 路径补测试

`tests/test_script_access.py`：`setUpClass` 里 `cls.real_pty_run = staticmethod(cls.s._pty_run)` 先存真身再 mock，新增 `_new_job()` 辅助与 6 个用例：

| 用例 | 覆盖点 | 平台 |
|---|---|---|
| `test_pty_run_reaps_and_closes_when_read_loop_breaks` | fd 抛 `ValueError`（模拟越界）时仍收尸 + 关 fd + 清 `JOBS["fd"]` | 全平台（假 fd） |
| `test_pty_run_returns_exit_code_on_eof` | 正常 EOF 返回退出码 | 全平台 |
| `test_pty_run_kills_group_when_child_outlives_pty` | 子进程赖着不退时走 `killpg` 分支 | 全平台 |
| `test_resolve_drop_happens_before_fork` | `sudo=0` 时 `_resolve_drop` 不被调用 | 全平台 |
| `test_pty_run_real_eof_and_exit_code` | 真跑 `/bin/sh -c 'echo hi; exit 3'`，断言输出含 `hi`、`rc == 3` | Linux-only |
| `test_pty_run_real_kill_group` | 真跑 `sleep 30` 并置 `killed`，断言及时结束、无僵尸 | Linux-only |

两个 Linux-only 用例在 Windows 上 `skip`（`wsl.exe` 被安全策略拦截、无 docker），需上机验证。

### 回归结果

```
python -m unittest discover -s tests -t tests
Ran 227 tests in 37.565s
OK (skipped=2)
```

`tests/test_script_access.py` 单项 22 项通过（2 skip）。这一节是打包 0.0.7.58 时的状态：R5/R6/R7/R8 当时未动，后续见第七章。

---

## 七、打包与后续修复（2026-12-10 16:15）

### 0.0.7.58 已打包（固化 R1–R4）

```
python s2hwctl/auto_pack.py --message "RK3568 复检修复：..."
{"built": true, "version": "0.0.7.58", "size": 913105, "checksum": "b144a322b013448ee03309f98f2d10ad"}
```

验证：FPK 24 成员 / app.tgz 41 成员；包内 `version = 0.0.7.58`、`checksum = b144a322b013448ee03309f98f2d10ad`（= app.tgz MD5，855,325 B）；`server.py`、`public/{index.html,style.css,linear-design.css,app.js}`、`cmd/{main,config_callback,install_callback}`、`wizard/config` 九个文件与源码逐字节一致。FPK 文件本身 MD5 `60e22e80b0be7991dff958eecf9b2368`。**未推真机。**

README 的 `本次更新` 章节与安装命令里的包名由打包脚本之外手工同步（auto_pack 只改第 5 行版本号）。

### 源码回滚到 0.0.7.58

期间曾试验性修过审计 M2/M3/M6/M7 与 L1–L8，用户随后指令「恢复到 0.0.7.58 版本，修复 R5/R6/R7」。以 0.0.7.58 的 FPK 为权威源，逐字节恢复：

- `app.tgz` 全部 41 个文件 → `s2hwctl/app/**`
- FPK 内 `cmd/*`、`wizard/*`、`manifest` → `s2hwctl/pkg/**`
- `index.html` 的 `app.js?v=395` 回退为 `394`，4 个测试文件的版本号断言同步回退

校验：app.tgz 全量逐字节一致；FPK 的 pkg 成员除 `LICENSE`（用户此前单独更新过仓库版本）外全部一致。

### R5 已修：把「建线程」这一步也节流

`_access_login_page()` 每来一个 `/login` 就 `threading.Thread(target=warm).start()`。`hwctl.warm_boot_snapshot()` 内部虽有 `_BOOT_BUSY` 占位和刷新间隔，但**线程已经建出来了**，进来判一次就退。`/login` 免鉴权、无频控，局域网刷它就能刷出成百上千个短命线程。

`server.py:83` 新增 `_warm_login_snapshot()`，`_access_login_page()` 里五行换成一行调用：

```python
_WARM_LOCK = threading.Lock()
_WARM_LAST = None        # None = 还没预热过

def _warm_login_snapshot():
    global _WARM_LAST
    warm = getattr(hwctl, "warm_boot_snapshot", None)
    if not warm:
        return
    gap = float(getattr(hwctl, "_BOOT_REFRESH_GAP", 2.0))
    now = time.monotonic()
    with _WARM_LOCK:
        if _WARM_LAST is not None and now - _WARM_LAST < gap:
            return
        _WARM_LAST = now
    try:
        threading.Thread(target=warm, daemon=True).start()
    except Exception:
        pass
```

关键点：锁内只判间隔+记时间戳、锁外起线程；间隔读 `hwctl._BOOT_REFRESH_GAP` 不各写一份常量；`_WARM_LAST` 初值必须 `None` 不能 `0.0`（Linux 开机首秒 `now - 0.0 < gap` 会吞掉首次预热）；起线程失败也记时间戳避免重试风暴。

测试（`tests/test_login_preload.py`，7 项）：50 次连调只起 1 线程、推过 gap 后起第 2 个、改 `_BOOT_REFRESH_GAP=100` 窗口跟着变、hwctl 无该函数时不起线程、`start()` 抛异常不外泄、源码扫描禁止 `_access_login_page` 体内再出现 `threading.Thread(`、真起服务连打 30 次 `/login` 断言采集 `call_count == 1`。

### R6 已修：并发上限与 backlog

`server.py:1322` 新增 `BoundedHTTPServer(ThreadingHTTPServer)`：

```python
MAX_WORKERS = 64
request_queue_size = 64

def __init__(self, *a, **kw):
    self._slots = threading.BoundedSemaphore(self.MAX_WORKERS)
    self._closing = False
    ThreadingHTTPServer.__init__(self, *a, **kw)

def shutdown(self):
    self._closing = True
    ThreadingHTTPServer.shutdown(self)

def process_request(self, request, client_address):
    while not self._slots.acquire(0.2):
        if self._closing:
            self.shutdown_request(request)
            return
    try:
        ThreadingHTTPServer.process_request(self, request, client_address)
    except Exception:
        self._slots.release()
        raise

def process_request_thread(self, request, client_address):
    try:
        ThreadingHTTPServer.process_request_thread(self, request, client_address)
    finally:
        self._slots.release()
```

`main()` 改用 `BoundedHTTPServer` 实例化。取不到槽位时等待（每 0.2 秒看一次 `_closing`），不直接丢连接；线程启动失败和请求线程结束两条路径都归还槽位。`backlog` 从 5 提到 64。

测试（`tests/test_audit_fixes.py`，3 项）：类常量与信号量实例化、`process_request_thread` 结束后归还槽位（先占满 64 个再验证能再拿到）、源码扫描确认 `main()` 用的是新类。

### R7 已修：systemd 单元资源上限 + main 的 ulimit

| 文件 | 新增 |
|---|---|
| `s2hw-daemon.service` | `LimitNOFILE=8192`、`MemoryMax=256M`、`TasksMax=64` |
| `s2hw-agent.service` | `LimitNOFILE=8192`、`MemoryMax=128M`、`TasksMax=32` |
| `pkg/cmd/main` | 启动前 `ulimit -n 8192 2>/dev/null || true` |

**服务端不归 systemd 单元管**——它由 `main` 用 `setsid nohup` 起，所以单元里的 `LimitNOFILE` 只覆盖两个 agent，服务端必须在 `main` 里自己抬。ulimit 失败不致命（老内核/受限容器可能拒绝），继续启动。

测试（`tests/test_audit_fixes.py`，2 项）：两个单元文件的三个上限字段；`main` 里 `ulimit -n 8192` 必须出现在 `setsid nohup` 之前，且 `bash -n` 通过。

### 回归结果

```
python -m unittest discover -s tests -t tests
Ran 239 tests in 38.184s
OK (skipped=2)
```

234 → 239（+5）。R5/R6/R7 不在 0.0.7.58 包里，已另打 **0.0.7.59** 收录（见下）。R8（= 审计 M3 + L4）与审计 M2/M6/M7、L1–L8 仍未修。

### 0.0.7.59 打包与一次白名单漏项

```
python s2hwctl/auto_pack.py --message "RK3568 复检加固：..."
```

首版包 914,214 B、app.tgz MD5 `4db5abf5…`，**逐字节校验发现两个 `.service` 仍是 0.0.7.58 的旧内容**——`repack.py` 的 `APP_REPL` 只列了 `agent/s2hw-daemon.py` / `agent/s2hw-agent.py`，没列 `agent/*.service`，于是 R7 的单元改动继承旧包，R7 等于没进包。这与之前漏 `wizard/upgrade` 是同一类问题。

修法：把 `agent/s2hw-daemon.service`、`agent/s2hw-agent.service` 加进 `APP_REPL`，再用 `repack.py` 以首发包为源原地重建同版本包（不新增版本号、不删旧包）：

```
app.tgz md5=584d086146fa78dc85854e72e8cae492  size=856527
wrote releases/S2控制台-0.0.7.59-….fpk (914494 bytes)
```

最终包验证：FPK 914,494 B / 文件 MD5 `e45e0b9970024c3122a70051bdc61dd2`；24 成员 / app.tgz 41 成员；`version = 0.0.7.59`、manifest `checksum = 584d086146fa78dc85854e72e8cae492` = app.tgz MD5；app.tgz 全量逐字节一致，包内 `s2hw-daemon.service` 含 `LimitNOFILE=8192`。`pkg/LICENSE` 与工作区不同是用户此前单独更新仓库版本所致，属预期。

打包后全量：`Ran 239 tests in 38.419s / OK (skipped=2)`。**未推 GitHub、未推真机。**


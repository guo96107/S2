"""RTC 时间校准（s2-power-wake.sh --sync）实现测试。

真机 fnOS 没有 util-linux 的 `hwclock` 命令（`hwclock: command not found`），
只有 `busybox hwclock`。旧实现 `command -v hwclock` 为假时整段校准被静默跳过，
RTC 漂移从未被校准。这里锁定修复后的行为：

  ① 源码同时支持 util-linux `hwclock` 与 `busybox hwclock` 两种实现；
  ② 有 `hwclock` 时优先用它（--systohc --utc --noadjfile）；
  ③ 没有 `hwclock` 时回退 `busybox hwclock -w -u`；
  ④ NTP 未同步（NTPSynchronized != yes）时两种都不调用；
  ⑤ 两者都不存在时不报错、不调用。

行为用例用 bash 函数 mock（`command -v` 能识别函数，不依赖 Windows 文件可执行位）。
若测试机自带真实 hwclock/busybox 导致“不存在”场景无法隔离，则跳过行为用例。
"""
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCHED_SH = ROOT / "s2hwctl" / "app" / "power" / "s2-power-schedule.sh"

# helper 里固定写死的前置 PATH，测试时替换成最小系统 PATH，避免真实命令干扰
_HELPER_PATH_LINE = (
    'export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
    '${PATH:+:$PATH}"'
)


def _read_source():
    return SCHED_SH.read_text(encoding="utf-8")


def _extract_helper_body():
    """从 s2-power-schedule.sh 提取生成的 helper 主体（第二个 heredoc）。"""
    src = _read_source()
    marker = "cat <<'EOF'\n"
    start = src.index(marker) + len(marker)
    end = src.index("\nEOF\n", start)
    return src[start:end]


def _bash_available():
    return shutil.which("bash") is not None


class PowerRtcSyncSourceTests(unittest.TestCase):
    """静态断言：源码里两种实现和回退顺序都在。"""

    def test_source_has_util_linux_hwclock(self):
        src = _read_source()
        self.assertIn("hwclock --systohc --utc --noadjfile", src)

    def test_source_has_busybox_fallback(self):
        src = _read_source()
        self.assertIn("command -v busybox", src)
        self.assertIn("busybox hwclock --help", src)
        self.assertIn("busybox hwclock -w -u", src)

    def test_sync_gate_still_requires_ntp_synchronized(self):
        src = _read_source()
        self.assertIn("timedatectl show -p NTPSynchronized --value", src)
        self.assertIn('= "yes"', src)

    @unittest.skipUnless(_bash_available(), "需要 bash 做语法检查")
    def test_shell_syntax_ok(self):
        r = subprocess.run(["bash", "-n", str(SCHED_SH)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


@unittest.skipUnless(_bash_available(), "需要 bash 执行 helper 行为测试")
class PowerRtcSyncBehaviorTests(unittest.TestCase):
    """用 bash 函数 mock 实跑 helper --sync，验证真实调用的命令与参数。"""

    def setUp(self):
        # 系统 PATH 若自带真实 hwclock/busybox，“不存在”场景无法隔离，跳过行为用例
        if shutil.which("hwclock") or shutil.which("busybox"):
            self.skipTest("系统自带 hwclock/busybox，无法隔离 mock")
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = os.path.join(self.tmp, "calls.log")

    def _run_sync(self, have_hwclock, have_busybox, ntp_yes=True):
        conf = os.path.join(self.tmp, "conf")
        with open(conf, "w", encoding="utf-8", newline="\n") as f:
            f.write("ENABLED=1\nBOOT_TIME=23:59\n")
        body = _extract_helper_body().replace(
            _HELPER_PATH_LINE, 'export PATH="/usr/bin:/bin"'
        )
        prelude = [
            "#!/bin/bash",
            'CONF="%s"' % conf.replace("\\", "/"),
            'MOCK_LOG="%s"' % self.log.replace("\\", "/"),
            'timedatectl() { [ "${MOCK_NTP:-yes}" = "yes" ] && echo yes || echo no; }',
        ]
        if have_hwclock:
            prelude.append('hwclock() { echo "hwclock $*" >> "$MOCK_LOG"; return 0; }')
        if have_busybox:
            prelude.append(
                'busybox() { if [ "$1" = "hwclock" ] && [ "$2" = "--help" ]; '
                'then return 0; fi; echo "busybox $*" >> "$MOCK_LOG"; return 0; }'
            )
        helper = os.path.join(self.tmp, "helper.sh")
        with open(helper, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(prelude) + "\n" + body)
        env = dict(os.environ)
        env["MOCK_NTP"] = "yes" if ntp_yes else "no"
        subprocess.run(["bash", helper, "--sync"], env=env,
                       capture_output=True, text=True, timeout=30)
        if not os.path.exists(self.log):
            return ""
        with open(self.log, encoding="utf-8") as f:
            return f.read()

    # ---- 用例 ----
    def test_prefers_util_linux_hwclock(self):
        log = self._run_sync(have_hwclock=True, have_busybox=True)
        self.assertIn("hwclock --systohc --utc --noadjfile", log)
        self.assertNotIn("busybox hwclock -w -u", log)

    def test_falls_back_to_busybox_hwclock(self):
        """真机场景：没有 hwclock 命令，只有 busybox hwclock。"""
        log = self._run_sync(have_hwclock=False, have_busybox=True)
        self.assertIn("busybox hwclock -w -u", log)
        self.assertNotIn("hwclock --systohc", log)

    def test_skips_when_ntp_not_synced(self):
        log = self._run_sync(have_hwclock=True, have_busybox=True, ntp_yes=False)
        self.assertEqual(log, "", "NTP 未同步时不应调用任何校准命令")

    def test_skips_when_no_tool_available(self):
        log = self._run_sync(have_hwclock=False, have_busybox=False)
        self.assertEqual(log, "", "两者都不存在时应静默跳过")


if __name__ == "__main__":
    unittest.main()

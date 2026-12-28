# 更新日志

## 0.0.7.86

- 修复设备重启后硬件守护（`s2hw-daemon`）无法启动的问题：重启会清空 tmpfs 的 `/run/s2hwctl`，而 systemd 单元 `ReadWritePaths` 指向该目录，路径不存在导致命名空间设置失败（`226/NAMESPACE`）、服务每 3 秒重启循环、页面一直显示「启动中」。现由 systemd 通过 `RuntimeDirectory=s2hwctl` 在启动前自动创建运行目录，`cmd/main` 启动守护前也兜底执行 `mkdir -p /run/s2hwctl`

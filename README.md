# 家电换新上门履约与可核销现场凭据

fixtures/site.json 保存场地、设备和业务约定。fixtures/shift.ndjson 为合成班次记录，所有人、设备及凭据编号用于室内联调。

## 现场记录

每个家庭的 location 以演练地点标识，接口观测用 mode 及 usable_until。运行报告 cycle 有设备开机号、会话、序列号及运行区段。验收范围由 models 指定。载具扫描 manifest 识别运输箱，站点 item_match 给出单件实物核对，returned 或 taken 表示站点有相应实际处置。
柜台 subsidy_issued 是历史核销事实。订单改机不等于换掉旧件，amend 同时指向原单和对应实际新机。替代机服役也按实物 serial 读回。

## 本地回放

使用 Python 3.11 或更新版本，程序仅依赖标准库。在仓库根目录运行 `python3 -m unittest -v` 可检查数据与回放连接。运行 `python3 device_feed.py inspect` 查看设备消息数。`python3 device_feed.py serve` 在本机 9060 端口开启 HTTP 服务。可通过 --port、--trace 和 --outbox 调整监听端口、输入记录和发件文件。

设备信封每行包含 cursor、device、event 和 payload。cursor 从 1 开始，表示消息到达顺序；设备自身的时刻、序列和身份保留在 payload。可能晚到的现场消息按样本中的到达顺序回放。

GET /events 的 after 参数是最后读到的 cursor，缺省为 0，limit 在 1 到 250 之间。返回 events 以及可供下次读取的 after。POST /outbox 接收包含 device 和 payload 的 JSON 对象，返回 HTTP 202 表示发件已记入本地文件。实际设备的接收、读回和动作由各设备输入提供。

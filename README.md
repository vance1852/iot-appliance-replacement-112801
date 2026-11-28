# 家电换新上门履约与可核销现场凭据

fixtures/site.json 保存场地、设备和业务约定。fixtures/shift.ndjson 为合成班次记录，所有人、设备及凭据编号用于室内联调。

## 现场记录

每个家庭的 location 以演练地点标识，接口观测用 mode 及 usable_until。运行报告 cycle 有设备开机号、会话、序列号及运行区段。验收范围由 models 指定。载具扫描 manifest 识别运输箱，站点 item_match 给出单件实物核对，returned 或 taken 表示站点有相应实际处置。
柜台 subsidy_issued 是历史核销事实。订单改机不等于换掉旧件，amend 同时指向原单和对应实际新机。替代机服役也按实物 serial 读回。

## 本地回放

使用 Python 3.11 或更新版本，程序仅依赖标准库。在仓库根目录运行 `python3 -m unittest -v` 可检查数据与回放连接。运行 `python3 device_feed.py inspect` 查看设备消息数。`python3 device_feed.py serve` 在本机 9060 端口开启 HTTP 服务。可通过 --port、--trace 和 --outbox 调整监听端口、输入记录和发件文件。

设备信封每行包含 cursor、device、event 和 payload。cursor 从 1 开始，表示消息到达顺序；设备自身的时刻、序列和身份保留在 payload。可能晚到的现场消息按样本中的到达顺序回放。

GET /events 的 after 参数是最后读到的 cursor，缺省为 0，limit 在 1 到 250 之间。返回 events 以及可供下次读取的 after。POST /outbox 接收包含 device 和 payload 的 JSON 对象，返回 HTTP 202 表示发件已记入本地文件。实际设备的接收、读回和动作由各设备输入提供。

## 逐户办件引擎

service_case.py 把四个通道的事件按到达游标折叠成逐户办件，所有结论可由事件流重放得到：

- 检测盒会话号断电后可重用，运行观测以 `(boot, session, serial)` 认领，绝不只凭 session 关联；开机与负载观测只认领到实际运行的序列号。
- 接口观测属于房间，按 `usable_until` 限定适用期，并要求模式与所选机型端口一致；运行时长须达到 models 的 `min_run_s`。
- 断联前只有 started、没有 complete 时，新机保留已到户状态并标记 `awaiting_retest`；同一序列号在后续开机补全完整运行后复测需求消除。
- 拆旧闸门：新机达到验收，或住户已接受、备用机资料适配且已交付的临时替代，才准许 taken；否则产生 take_blocked 指令。
- 备用机按序列号互斥，不能被两户同时领走；型号端口与房间不符或住户未接受时申请 blocked 并附原因。
- 运输箱 manifest 与到站扫码只证明路线和已过可退节点，不把有效处置认到某一户；必须有 item_match 单件实物核对且站点 accept 类型一致才记 accepted。
- 回收更正 correction 重新路由实物：原核对件进入 disputed，已核销凭据转为 held 并保留 issued/held 追溯链，受影响办件等待重新认证。
- 补报窗口三态由 `old_window_state` 给出：`in_transit`（仅 taken）、`past_return_node`（已到站扫码或已核对）、`disputed`（实物归属有争议）。
- 改单 amend 必须保留同一旧件；改单后补报旧机签收可保住办件资格，但原新机的试运行不能充当新单证据（验收按序列号分别认领）。
- subsidy_issued 在三项条件（新机可装、旧机已验收、同一次实际处置）齐备且序列号对得上时才成立，否则记 subsidy_invalid；核销后的实物更正会把凭据置为 held。
- `resident_desk` 逐户告知：欠着哪项现场服务、哪张凭据已可办、当前是等机（delivery_new）、等安装复测（install_retest）、等原机处置（old_disposal）还是等重新认证（old_recertification）。

## 引擎回放与联调

`python3 service_case.py replay` 输出逐户办件快照，`desk` 输出住户柜台告知，`decisions` 输出确认台产生的指令。`sync` 在回放同时把指令发到发件出口：不给 `--feed` 时追加到 `--outbox` 本地文件，给出 `--feed http://127.0.0.1:9060` 时经回放服务 POST /outbox 发出，形成设备回放与办理台的闭环。全局参数放在子命令之前，例如 `python3 service_case.py --feed http://127.0.0.1:9060 sync`。

测试除回放契约外，还覆盖会话号重用、接口适用期、断联复测、拆旧闸门、备用机互斥与适配、路线与实物核对区分、补报三态、改单资格保留、核销后更正追溯及发件出口，共两个测试文件，仍以 `python3 -m unittest -v` 运行。

# 楼宇结构观测值守站

面向老旧楼宇物业的本地值守服务。它把网关采样归到实装测点，将过阈和不确定证据保存在同一份冻结判读中，并支持从现场复检到接收台实际收件。自带合成巡检，数据与人员均为演练用途。判读供现场复检调度使用。

## 启动与验收

使用 Python 3.11 和锁定的 requirements.txt。依赖已安装后可离线启动和验收。

```text
python -m uvicorn station.api:app --host 127.0.0.1 --port 8000
python -m unittest discover -s tests -v
python -m station.demo
```

服务默认使用当前目录的 `station.sqlite3`。通过环境变量 `STATION_DB` 可指定持久化路径。使用浏览器访问本机 `/docs` 可查看 API。演练在独立临时库内经过真实 FastAPI 路由，首次发出移交件后重新打开数据库，再核正文和登记回执。

## 巡检接口

| 办理环节 | 路径 | 业务字段 |
| --- | --- | --- |
| 登记楼区 | `POST /zones` | `id`、`building`、`name`、`min_points`、`max_gap_ms`、`at` |
| 登记测点 | `POST /points` | `id`、`zone`、`name`、`unit`、`lower`、`upper`、`max_error`、`at` |
| 登记网关 | `POST /devices` | `id`、`protocol`、`tick_ms`、`max_drift_ppm`、`max_age_ms`、`at` |
| 接装与拆离 | `POST /points/{point}/bindings`、`POST /points/{point}/detach` | 接装提供 `device`、`channel`、`start`、`reason`。拆离提供 `binding`、`end`、`reason` |
| 校准 | `POST /bindings/{binding}/calibrations` | `valid_from`、`scale`、`offset`、`uncertainty`、`raw_low`、`raw_high`、`reference` |
| 启动与上行 | `POST /devices/{device}/boots`、`POST /devices/{device}/packets` | 启动提供 `token`、`tick`、`at`、`anchor_error`。上行提供 `boot`、`arrived`、`records` |
| 冻结窗口 | `POST /reviews` | `id`、`zone`、`start`、`end`、`cutoff`、`at` |
| 现场复检 | `POST /work`、`POST /work/{id}/actions`、`POST /work/{id}/checks` | 签发提供 `id`、`review`、`at`、`due`。动作提供 `action`、`actor`、`revision`、`at`、`note`，延期还需 `due`。读数提供 `id`、`point`、`at`、`value`、`error`、`tech`、`method`、`note`、`revision` |
| 移交与签收 | `POST /reports`、`POST /reports/{id}/receipt` | 发出提供 `id`、`review`、`destination`、`at`。实收提供 `destination`、`digest`、`receipt`、`at` |

读接口包括测点安装履历 `/points/{id}`、按入账顺序读取的 `/devices/{id}/samples`，以及 `/reviews/{id}`、`/work/{id}`、`/reports/{id}`。交班从 `/zones/{id}/readiness?at=...` 查看当前装接与有效测值，从 `/zones/{id}/handover?now=...` 查看办理状态。`/destinations/{id}/outbox?pending=true` 提供未签收队列，`/audit` 按编号提供业务留痕。列表以返回的 `cursor` 作为下一页的 `after` 参数。

## 来件与证据规则

- 所有站点时刻用 Unix 毫秒，可由站内可信接入程序和操作终端提供。绑定、校准与观察窗口按左闭右开计算。读码经倍率、零偏与不确定量生成数值区间。支持 `mm`、`urad`、`ue` 及每个测点的独立正常带。
- `binary` 来件为 12 字节大端帧的十六进制文本。字段依次是 `A7`、版本 `01`、通道、16 位样号、16 位刻度、16 位有符号读码、标记和 CRC-16/CCITT-FALSE。旧式刻度圈次由启动锚点和补传范围确定。`object` 来件提供 `channel`、`counter`、`tick`、`wraps`、`raw`、`flags`，样号和时标独立回卷。标记位 1、2、4 分别表示故障、维保模式、饱和。
- 每个包最多 64 条。同一启动周期内，重复来件返回原归档结果。样号冲突或刻度无法唯一归属时拒绝整包。若时钟误差跨过装接或校准边界，证据显示无法归属的原因。回卷与补传仍受设备重启和到站年龄限制。
- 判读使用到站截止时间内的样本。连续值证据须来自同一接装、校准及启动周期，且间距在该楼区容许范围内。按物理测点计数，方向分别聚合。足够同向证据为 `corroborated`。有过阈、触阈或覆盖缺口而需核验时标为 `verify`。常态覆盖足够为 `routine`。同一判读编号再次查询返回原证据。
- `claim` 领用、`release` 退回、`renew` 延期、`close` 签结。领取发起新一轮，既往实测仍可查看。本轮每个冻结目标须有领取人读数与更晚的独立签结人读数，二者方法不同、正常带内且不确定区间交叠。办理和读数写入以任务版本做并发检查。
- 移交冻结正文包含判读与实际签结引用，目的地参与摘要计算。接收方可将报告 JSON 交给 `python -m station.receiver` 核对正文，使用 `--help` 查看实收参数。实收凭据只能认领一件；原凭据重放返回同一记录。摘要用于正文一致性核对。服务按本地可信操作环境设计。

`station/demo.py` 给出了完整合成包和现场复检记录。`tests/` 使用临时文件库验证退回、并发领用、冷重启、多协议补传及错误签收等情形。

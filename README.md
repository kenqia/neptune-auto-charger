# Neptune 自动续充

Neptune 在北京时间 05:45–07:00 检查昨晚的断电订单。设备可用、原端口空闲后，脚本向 Neptune 请求续充并等待设备确认。历史查询失败、设备未到开放时段、端口暂不可用时，每次尝试结束后最多等待两分钟再查。已查到同一设备和端口的新有效订单时，脚本直接退出。

## 配置 GitHub Actions

1. 在仓库的 **Settings → Secrets and variables → Actions** 设置 `NEPTUNE_OPEN_ID`、`NEPTUNE_AREA_ID` 和 `NEPTUNE_EMPLOYEE_ID`。区域已有配置时沿用原值。
2. 在 **Actions → Neptune Auto Charge → Run workflow** 保留 **只读预览**，再运行。预览只查询账户、订单和设备状态。
3. 查看运行摘要。设备未到可用时段时，`preview_station_closed` 表示已经匹配到断电订单。没有匹配订单时显示 `no_eligible_order`。

`NEPTUNE_OPEN_ID` 和 `NEPTUNE_EMPLOYEE_ID` 来自你在 Neptune 小程序里的账户。将这两项保存在 GitHub Secrets 或本地 `.env` 中，提交配置示例时使用 `.env.example`。余额低于 1 元时脚本会等待余额恢复，窗口结束后退出。

GitHub 的两个兜底触发时间是北京时间 06:13 和 06:33。GitHub 会延迟或丢弃定时事件。对开始时间有要求时，从你控制的常开机器主动触发同一个 workflow。[GitHub 定时事件说明](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

## 用 Windows 在 05:53 主动触发

1. 在使用 Windows 的账户下安装并登录 GitHub CLI。运行 `gh api user --jq .login` 验证登录账户。
2. 在仓库目录用 PowerShell 运行脚本。脚本为 `kenqia/neptune-auto-charger` 的 `main` 创建一个 `Neptune Auto Recharge` 任务，使用 Windows 上现有的 GitHub CLI 登录，Neptune 凭据仍由 GitHub Actions 提供。如果用于 fork，先将脚本中的仓库名改为对应仓库。

   ```powershell
   .\schedule-windows.ps1
   ```

3. 查看输出中的 `NextRunTime`，确认下一次是北京时间 05:53。让 Windows 届时保持唤醒、联网和已登录。锁屏时任务仍可运行。
4. 需要撤回时，在任务计划程序删除 `Neptune Auto Recharge`，或运行 `Unregister-ScheduledTask -TaskName 'Neptune Auto Recharge'`。

## 核验一次续充

1. 在午夜断电后用小程序记录原订单的结束时间和结束原因，保持车辆插在原端口。脚本匹配北京时间前一天 23:30 至当天 00:35 的断电订单。
2. 清晨查看 Actions 的运行摘要。 `confirmed_start` 表示设备接口确认了启动。 `existing_order` 会列出已查到的新订单时间。 `unconfirmed_*` 和 `no_eligible_order` 表示本次没有确认续充。
3. 打开小程序，确认同一端口出现新订单并显示正在充电。对照复电和订单开始时间判断是否准时。

## 本地运行

在仓库目录安装依赖，为环境变量或本地 `.env` 配置同样的三个 Neptune 字段。

```sh
python -m pip install -r requirements.txt
python -m unittest discover -p 'test_*.py'
python main.py --dry-run
```

在 VPS 或其他常开机器上，可由每天 05:53 的定时任务运行 `python main.py --morning`。它按北京时间判断清晨续充窗口。 `python main.py` 保留原有手动尝试模式。

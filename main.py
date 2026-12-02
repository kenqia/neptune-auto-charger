"""
Neptune 自动充电脚本

功能：
1. 检测昨天 23:30 至今天 00:35 因断电结束的充电记录
2. 如果存在，自动在同一设备/端口恢复充电
3. 按余额最大化充电，最长 480 分钟
4. 支持在清晨复电窗口内持续重试

用法：
    python main.py

定时续充：
    python main.py --morning
"""

import argparse
import aiohttp
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple
from enum import Enum

from charge_confirmation import (
    CONFIRMATION_INTERVAL_SECONDS,
    MAX_CONFIRMATION_ATTEMPTS,
    confirm_charge,
)
from charge_request import build_charge_params
from ports import is_port_free
from config import (
    OPEN_ID,
    AREA_ID,
    EMPLOYEE_ID,
    BASE_URL,
    POWER_OFF_WINDOW_START_HOUR,
    POWER_OFF_WINDOW_START_MINUTE,
    POWER_OFF_WINDOW_END_HOUR,
    POWER_OFF_WINDOW_END_MINUTE,
    POWER_OFF_END_TYPE,
    validate_config,
)

# 重试配置
MAX_RETRIES = 3          # 最大重试次数
RETRY_INTERVAL = 10 * 60  # 重试间隔（秒）= 10 分钟
MORNING_START_HOUR = 5
MORNING_START_MINUTE = 45
MORNING_END_HOUR = 7
MORNING_RETRY_INTERVAL = 120

# 时区：北京时间 UTC+8
TZ_BEIJING = timezone(timedelta(hours=8))

# HTTP 请求头
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/142.0 Mobile Safari/537.36 MicroMessenger/8.0",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Origin": BASE_URL,
    "Referer": f"{BASE_URL}/wx/indexn.html?openId={OPEN_ID}&areaid={AREA_ID}",
    "Accept": "*/*",
}


class ChargeResult(Enum):
    """充电结果"""
    SUCCESS = "success"           # 成功
    NO_RECORD = "no_record"       # 无断电记录（不需要重试）
    PORT_BUSY = "port_busy"       # 端口被占用（需要重试）
    OUTSIDE_WORK_TIME = "outside_work_time"
    ALREADY_RECOVERED = "already_recovered"
    ERROR = "error"               # 其他错误（需要重试）
    DRY_RUN = "dry_run"           # 仅预览，不启动充电


def log(message: str):
    """带时间戳的日志"""
    now = datetime.now(TZ_BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {message}", flush=True)


def beijing_now() -> datetime:
    return datetime.now(TZ_BEIJING)


def report(result: str, message: str, exit_code: int) -> int:
    log(f"[{result}] {message}")
    if output := os.getenv("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write(f"recovery_status={result}\n")
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write("## Neptune 续充结果\n\n")
            stream.write(f"- 北京时间 {beijing_now():%Y-%m-%d %H:%M:%S}\n")
            stream.write(f"- `{result}` {message}\n")
    return exit_code


async def get_user_info(session: aiohttp.ClientSession) -> Optional[dict]:
    """获取用户信息"""
    url = f"{BASE_URL}/wxn/getUserInfo"
    data = {"openId": OPEN_ID, "areaId": AREA_ID}
    async with session.post(url, data=data, headers=HEADERS) as resp:
        result = await resp.json()
        if result.get("success"):
            return result.get("obj")
    return None


async def get_charge_log(session: aiohttp.ClientSession, term: str) -> list:
    """获取指定月份的充电历史记录"""
    url = f"{BASE_URL}/wxn/getChargeLog"
    data = {"employeeid": EMPLOYEE_ID, "term": term}
    async with session.post(url, data=data, headers=HEADERS) as resp:
        result = await resp.json()
        records = result.get("obj")
        if result.get("success") and (records is None or isinstance(records, list)):
            return records or []
    raise ValueError("充电历史接口查询失败")


async def get_device_info(session: aiohttp.ClientSession, devaddress: str) -> Optional[dict]:
    """获取设备信息"""
    url = f"{BASE_URL}/wxn/getDeviceInfo"
    data = {"areaId": AREA_ID, "devaddress": devaddress}
    async with session.post(url, data=data, headers=HEADERS) as resp:
        result = await resp.json()
        if result.get("success"):
            return result.get("obj")
    return None


async def begin_charge(
    session: aiohttp.ClientSession,
    devaddress: str,
    port: str,
    money: int,
    device_info: dict,
) -> dict:
    """启动充电（两步调用）"""
    url = f"{BASE_URL}/wxn/beginCharge"
    params = build_charge_params(
        devaddress,
        port,
        money,
        device_info,
        AREA_ID,
        OPEN_ID,
    )

    # 第一次调用 - 获取 msgflag
    async with session.post(url, data=params, headers=HEADERS) as resp:
        result1 = await resp.json()

    if not result1.get("success"):
        return {"success": False}

    msgflag = result1.get("obj")
    if not msgflag:
        return {"success": False, "msg": "未获取到 msgflag"}

    # 后续调用 - 使用同一个 msgflag 等待设备响应
    params["msgflag"] = msgflag
    log(
        f"已获取启动凭据，将每 {CONFIRMATION_INTERVAL_SECONDS} 秒确认一次，"
        f"最多 {MAX_CONFIRMATION_ATTEMPTS} 次"
    )

    def log_confirmation(attempt: int, result: dict):
        if result.get("success"):
            log(f"设备确认第 {attempt}/{MAX_CONFIRMATION_ATTEMPTS} 次成功")
        else:
            log(f"设备确认第 {attempt}/{MAX_CONFIRMATION_ATTEMPTS} 次未成功")

    return await confirm_charge(
        session,
        url,
        params,
        HEADERS,
        on_result=log_confirmation,
    )


def find_power_off_record(
    logs: list,
    now: Optional[datetime] = None,
) -> Optional[dict]:
    """
    查找断电记录

    条件：
    1. endtype = 39（断电结束）
    2. 结束时间在【昨天 23:30 - 今天 00:35】之间
    3. 必须是昨天/今天的记录，不能是更早的
    """
    now = now or datetime.now(TZ_BEIJING)
    today = now.date()
    yesterday = today - timedelta(days=1)

    # 构造精确的时间窗口（包含日期）
    window_start = datetime(
        yesterday.year, yesterday.month, yesterday.day,
        POWER_OFF_WINDOW_START_HOUR, POWER_OFF_WINDOW_START_MINUTE,
        tzinfo=TZ_BEIJING
    )
    window_end = datetime(
        today.year, today.month, today.day,
        POWER_OFF_WINDOW_END_HOUR, POWER_OFF_WINDOW_END_MINUTE,
        tzinfo=TZ_BEIJING
    )

    log(f"检测时间窗口: {window_start.strftime('%Y-%m-%d %H:%M')} ~ {window_end.strftime('%Y-%m-%d %H:%M')}")

    latest_record = None
    latest_end_time = window_start
    for record in logs:
        endtype = record.get("endtype")
        enddt = record.get("enddt")

        if str(endtype) != str(POWER_OFF_END_TYPE):
            continue

        if not str(enddt).isdecimal():
            continue

        # enddt 是毫秒时间戳
        end_time = datetime.fromtimestamp(int(enddt) / 1000, tz=TZ_BEIJING)

        # 关键检查：结束时间必须在精确的时间窗口内（包含日期）
        if latest_end_time <= end_time <= min(now, window_end):
            latest_record = record
            latest_end_time = end_time

    return latest_record


async def try_charge(session: aiohttp.ClientSession, dry_run: bool = False) -> Tuple[ChargeResult, str]:
    """
    尝试充电

    Returns:
        (ChargeResult, message)
    """
    try:
        # 1. 获取用户信息
        log("获取用户信息...")
        user_info = await get_user_info(session)
        if not user_info:
            return ChargeResult.ERROR, "获取用户信息失败"

        balance = user_info.get("readyaccountmoney", 0)
        log(f"当前余额: {balance / 100:.2f} 元")

        if balance < 100:
            return ChargeResult.ERROR, "余额不足 1 元"

        # 2. 获取充电历史
        now = datetime.now(TZ_BEIJING)
        logs = []

        term_this = now.strftime("%Y%m")
        log(f"获取 {term_this} 充电历史...")
        logs.extend(await get_charge_log(session, term_this))

        if now.day == 1:
            last_month = now.replace(day=1) - timedelta(days=1)
            term_last = last_month.strftime("%Y%m")
            log(f"获取 {term_last} 充电历史...")
            logs.extend(await get_charge_log(session, term_last))

        if not logs:
            return ChargeResult.NO_RECORD, "无充电历史记录"

        log(f"共获取 {len(logs)} 条充电记录")

        # 3. 查找断电记录
        log("检查断电记录...")
        record = find_power_off_record(logs, now=now)
        if not record:
            return ChargeResult.NO_RECORD, "未找到符合条件的断电记录"

        devaddress = str(record.get("devaddress") or "")
        port = record.get("devport")
        if not devaddress or port is None:
            return ChargeResult.ERROR, "断电记录缺少设备或端口"
        log("找到符合条件的断电记录")
        cutoff = int(record["enddt"])
        for other in logs:
            created = str(other.get("createDate"))
            if (
                str(other.get("devaddress")) == devaddress
                and str(other.get("devport")).lstrip("0") == str(port).lstrip("0")
                and str(other.get("dealmark")) in {"0", "1"}
                and created.isdecimal()
                and int(created) > cutoff
            ):
                started = datetime.fromtimestamp(int(created) / 1000, tz=TZ_BEIJING)
                return ChargeResult.ALREADY_RECOVERED, f"该端口在 {started:%H:%M:%S} 已创建续充订单"

        # 4. 获取设备信息
        log(f"获取设备 {devaddress} 信息...")
        device_info = await get_device_info(session, devaddress)
        if not device_info:
            return ChargeResult.ERROR, "获取设备信息失败"
        if str(device_info.get("isWorkTime")) == "0":
            return ChargeResult.OUTSIDE_WORK_TIME, "设备尚未进入可用时段"

        portstatur = device_info.get("portstatur", "")
        log(f"端口状态: {portstatur}")

        # 5. 检查端口是否空闲
        if not is_port_free(portstatur, port):
            return ChargeResult.PORT_BUSY, f"端口 {port} 非空闲（可能充电桩未开启）"

        log(f"端口 {port} 空闲，准备充电")

        if dry_run:
            params = build_charge_params(
                devaddress,
                port,
                balance,
                device_info,
                AREA_ID,
                OPEN_ID,
            )
            log("DRY RUN — 充电未启动")
            log(f"预览: 设备={params['devaddress']}, 物理端口={params['port']}")
            log(f"预览: money 请求选项={params['money']}")
            log(f"预览: 可用余额 / beforemoney={params['beforemoney']}")
            return ChargeResult.DRY_RUN, "DRY RUN — charging not started / 充电未启动"

        # 再次读取设备状态，降低多个独立 workflow 同时启动时的竞争风险。
        log(f"再次确认设备 {devaddress} 的端口状态...")
        latest_device_info = await get_device_info(session, devaddress)
        if not latest_device_info:
            return ChargeResult.ERROR, "再次获取设备信息失败"
        if str(latest_device_info.get("isWorkTime")) == "0":
            return ChargeResult.OUTSIDE_WORK_TIME, "设备尚未进入可用时段"

        latest_port_status = latest_device_info.get("portstatur", "")
        log(f"最新端口状态: {latest_port_status}")
        if not is_port_free(latest_port_status, port):
            return ChargeResult.PORT_BUSY, (
                f"端口 {port} 在启动前变为非空闲"
                "（可能已被其他运行占用或充电桩未开启）"
            )

        # 使用最新一次读取到的设备参数启动充电。
        device_info = latest_device_info

        # 6. 启动充电
        log(f"启动充电: 设备={devaddress}, 端口={port}, 金额={balance / 100:.2f}元")
        result = await begin_charge(session, devaddress, port, balance, device_info)

        if result.get("success"):
            return ChargeResult.SUCCESS, f"设备={devaddress}, 端口={port}, 金额={balance / 100:.2f}元"
        else:
            return ChargeResult.ERROR, "设备未确认充电启动"

    except Exception as e:
        return ChargeResult.ERROR, f"查询或启动时发生异常（{type(e).__name__}）"


async def main(dry_run: bool = False, morning: bool = False) -> int:
    log("=" * 50)
    log("Neptune 自动充电脚本启动")
    if dry_run:
        log("DRY RUN — 仅评估一次，充电未启动")
    elif morning:
        log("清晨续充窗口为北京时间 05:45–07:00，每两分钟重试")
    else:
        log(f"重试策略: 最多 {MAX_RETRIES} 次，间隔 {RETRY_INTERVAL // 60} 分钟")
    log("=" * 50)

    # 验证配置
    config_errors = validate_config()
    if config_errors:
        for err in config_errors:
            log(f"配置错误: {err}")
        log("请检查 .env 文件配置")
        return report("configuration_error", "续充配置不完整", 1)

    timeout = aiohttp.ClientTimeout(total=30)
    attempts = 1 if dry_run else MAX_RETRIES
    deadline = None
    if morning:
        now = beijing_now()
        start = now.replace(hour=MORNING_START_HOUR, minute=MORNING_START_MINUTE, second=0, microsecond=0)
        deadline = now.replace(hour=MORNING_END_HOUR, minute=0, second=0, microsecond=0)
        if not start <= now < deadline:
            return report("outside_window", "任务启动时间不在清晨续充窗口内", 1)

    attempt = 0
    result = ChargeResult.ERROR
    while (deadline and beijing_now() < deadline) or (not morning and attempt < attempts):
        attempt += 1
        log(f"--- 第 {attempt} 次尝试 ---")
        async with aiohttp.ClientSession(timeout=timeout) as session:
            result, message = await try_charge(session, dry_run=dry_run)
        log(f"结果 [{result.value}] {message}")

        if result == ChargeResult.DRY_RUN:
            return report("preview_ready", "已核对昨晚订单和端口，预览完成", 0)

        if result == ChargeResult.SUCCESS:
            return report("confirmed_start", "设备已确认充电启动", 0)
        if result == ChargeResult.ALREADY_RECOVERED:
            return report("existing_order", message, 0)
        if dry_run and result == ChargeResult.OUTSIDE_WORK_TIME:
            return report("preview_station_closed", "已查到断电订单，设备当前不在可用时段", 0)
        if result == ChargeResult.NO_RECORD and not morning:
            return report("no_eligible_order", "本次查询没有符合条件的断电订单", 0)

        if deadline:
            remaining = (deadline - beijing_now()).total_seconds()
            if remaining <= 0:
                break
            await asyncio.sleep(min(MORNING_RETRY_INTERVAL, remaining))
        elif attempt < attempts:
            await asyncio.sleep(RETRY_INTERVAL)

    if dry_run:
        return report(f"preview_{result.value}", "只读预览结束，请查看查询结果", 1)
    if result == ChargeResult.NO_RECORD:
        return report("no_eligible_order", "窗口结束时仍未找到符合条件的断电订单", 1)
    return report(f"unconfirmed_{result.value}", "退出前未取得设备确认或查到续充订单", 1)


def parse_args():
    parser = argparse.ArgumentParser(description="Neptune 自动充电脚本")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="评估并预览充电请求，但不启动充电",
    )
    mode.add_argument("--morning", action="store_true", help="仅在北京时间 05:45–07:00 尝试续充")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()

    # 修复 Windows 终端编码
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")

    raise SystemExit(asyncio.run(main(dry_run=args.dry_run, morning=args.morning)))

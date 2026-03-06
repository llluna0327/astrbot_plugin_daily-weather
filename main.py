from __future__ import annotations

import asyncio
import contextlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star, register
from astrbot.api import logger


@register(
    "daily_weather",
    "Oxygen",
    "每日 8:00 天气播报 + 穿搭建议（严格省市匹配，一个地区一条消息）",
    "2.0.0",
)
class DailyWeatherPlugin(Star):
    """
    功能概览
    --------
    - /weather_set_area  省份 城市   — 设置唯一播报地区（覆盖旧地区）
    - /weather_add_area  省份 城市   — 追加播报地区（一个地区一条消息）
    - /weather_remove_area 省份 城市 — 删除某个播报地区
    - /weather_list                  — 查看已配置的地区列表
    - /weather_set_target            — 手动设置播报目标会话（自动记录当前会话）
    - /weather_enable / weather_disable — 开关每日定时播报
    - /weather_status                — 查看当前配置状态
    - /weather_now                   — 立即获取一次天气播报
    - /weather_help                  — 查看帮助信息

    管理员权限：使用 AstrBot 内置 event.is_admin() 判断。
    """

    def __init__(self, context: Context):
        super().__init__(context)
        self.config_path = os.path.join(os.path.dirname(__file__), "weather_config.json")
        self.config: Dict[str, Any] = {
            "enabled": True,
            # 存储 unified_msg_origin 格式，如 "aiocqhttp_xxx:GroupMessage:123456"
            "target_session": "",
            "areas": [],
            # areas 元素格式:
            # {
            #   "province": "广东省",
            #   "city":     "深圳市",
            #   "display":  "深圳市 广东省 中国",
            #   "lat":      22.5431,
            #   "lon":      114.0579
            # }
        }
        self._task: Optional[asyncio.Task] = None

        try:
            self.tz = ZoneInfo("Asia/Shanghai")
        except Exception:
            self.tz = timezone(timedelta(hours=8))

    # ================================================================
    # 生命周期
    # ================================================================
    async def initialize(self):
        self._load_config()
        self._task = asyncio.create_task(self._daily_loop())
        logger.info("[daily_weather] 插件已初始化，定时播报任务已启动。")

    async def terminate(self):
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        logger.info("[daily_weather] 插件已卸载。")

    # ================================================================
    # 指令：设置唯一地区（覆盖）
    # ================================================================
    @filter.command("weather_set_area")
    async def cmd_set_area(self, event: AstrMessageEvent, province: str = "", city: str = ""):
        """设置唯一播报地区（覆盖旧地区）\n用法：/weather_set_area 广东省 深圳市"""

        if not province or not city:
            yield event.plain_result("用法：/weather_set_area 省份 城市\n示例：/weather_set_area 广东省 深圳市")
            return

        geo = await asyncio.to_thread(self._geocode_strict, province, city)
        if not geo:
            yield event.plain_result(
                f"❌ 未找到严格匹配的地区：{province} {city}\n"
                "请确认省份和城市名称完全一致（如：广东省 深圳市）。"
            )
            return

        self.config["areas"] = [geo]
        self._auto_save_session(event)
        self._save_config()

        yield event.plain_result(
            f"✅ 已设置唯一播报地区：{province} {city}\n"
            f"📍 播报目标：{self.config.get('target_session') or '未识别，请用 /weather_set_target'}\n"
            f"📢 状态：{'开启' if self.config.get('enabled') else '关闭'}"
        )

    # ================================================================
    # 指令：追加地区
    # ================================================================
    @filter.command("weather_add_area")
    async def cmd_add_area(self, event: AstrMessageEvent, province: str = "", city: str = ""):
        """追加播报地区（一个地区一条消息）\n用法：/weather_add_area 江苏省 苏州市"""


        if not province or not city:
            yield event.plain_result("用法：/weather_add_area 省份 城市\n示例：/weather_add_area 江苏省 苏州市")
            return

        geo = await asyncio.to_thread(self._geocode_strict, province, city)
        if not geo:
            yield event.plain_result(
                f"❌ 未找到严格匹配的地区：{province} {city}\n"
                "请确认省份和城市名称完全一致。"
            )
            return

        areas: List[Dict[str, Any]] = list(self.config.get("areas") or [])
        idx = self._find_area_index(areas, province, city)
        if idx >= 0:
            areas[idx] = geo
            action = "更新"
        else:
            areas.append(geo)
            action = "新增"

        self.config["areas"] = areas
        self._auto_save_session(event)
        self._save_config()

        yield event.plain_result(
            f"✅ {action}地区成功：{province} {city}\n"
            f"当前地区数量：{len(areas)}"
        )

    # ================================================================
    # 指令：删除地区
    # ================================================================
    @filter.command("weather_remove_area")
    async def cmd_remove_area(self, event: AstrMessageEvent, province: str = "", city: str = ""):
        """删除播报地区\n用法：/weather_remove_area 广东省 深圳市"""


        if not province or not city:
            yield event.plain_result("用法：/weather_remove_area 省份 城市")
            return

        areas: List[Dict[str, Any]] = list(self.config.get("areas") or [])
        new_areas = [a for a in areas if not (a.get("province") == province and a.get("city") == city)]

        if len(new_areas) == len(areas):
            yield event.plain_result(f"❌ 未找到该地区：{province} {city}")
            return

        self.config["areas"] = new_areas
        self._save_config()
        yield event.plain_result(f"✅ 已删除地区：{province} {city}\n当前地区数量：{len(new_areas)}")

    # ================================================================
    # 指令：查看地区列表
    # ================================================================
    @filter.command("weather_list")
    async def cmd_list_areas(self, event: AstrMessageEvent):
        """查看已配置的播报地区列表"""
        areas = self.config.get("areas") or []
        if not areas:
            yield event.plain_result("📋 当前未配置任何播报地区。\n请使用 /weather_set_area 或 /weather_add_area 添加。")
            return

        lines = [f"📋 已配置 {len(areas)} 个播报地区："]
        for i, a in enumerate(areas, 1):
            lines.append(f"  {i}. {a.get('province', '')} {a.get('city', '')}")
        yield event.plain_result("\n".join(lines))

    # ================================================================
    # 指令：设置播报目标会话
    # ================================================================
    @filter.command("weather_set_target")
    async def cmd_set_target(self, event: AstrMessageEvent):
        """设置当前会话为播报目标\n在目标群/私聊中直接发送 /weather_set_target 即可"""


        session_str = self._get_session_str(event)
        if not session_str:
            yield event.plain_result("❌ 无法识别当前会话，请在群聊或私聊中使用此命令。")
            return

        self.config["target_session"] = session_str
        self._save_config()
        yield event.plain_result(f"✅ 已设置播报目标为当前会话\n🔑 session: {session_str}")

    # ================================================================
    # 指令：开关播报
    # ================================================================
    @filter.command("weather_enable")
    async def cmd_enable(self, event: AstrMessageEvent):
        """开启每日 8:00 天气播报"""
        self.config["enabled"] = True
        self._save_config()
        yield event.plain_result("✅ 每日 8:00 天气播报已开启。")

    @filter.command("weather_disable")
    async def cmd_disable(self, event: AstrMessageEvent):
        """关闭每日 8:00 天气播报"""
        self.config["enabled"] = False
        self._save_config()
        yield event.plain_result("✅ 每日 8:00 天气播报已关闭。")

    # ================================================================
    # 指令：查看状态
    # ================================================================
    @filter.command("weather_status")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看当前天气播报配置状态"""
        areas = self.config.get("areas") or []
        area_lines = "\n".join(
            f"  {i}. {a.get('province', '')} {a.get('city', '')}" for i, a in enumerate(areas, 1)
        ) if areas else "  (未设置)"

        enabled = self.config.get("enabled", False)
        target = self.config.get("target_session") or "(未设置)"

        yield event.plain_result(
            "📊 天气播报状态\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🔔 定时播报：{'开启' if enabled else '关闭'}\n"
            f"🎯 播报目标：{target}\n"
            f"🌍 地区数量：{len(areas)}\n"
            f"📍 地区列表：\n{area_lines}"
        )

    # ================================================================
    # 指令：立即播报
    # ================================================================
    @filter.command("weather_now")
    async def cmd_weather_now(self, event: AstrMessageEvent):
        """立即获取一次天气播报（按地区逐条返回）"""
        areas = self.config.get("areas") or []
        if not areas:
            yield event.plain_result("❌ 未设置地区，请先用 /weather_set_area 或 /weather_add_area 添加。")
            return

        for area in areas:
            report = await self._build_report(area)
            if report:
                yield event.plain_result(report)
            else:
                yield event.plain_result(
                    f"❌ 【{area.get('province', '')} {area.get('city', '')}】天气数据获取失败。"
                )

    # ================================================================
    # 指令：帮助
    # ================================================================
    @filter.command("weather_help")
    async def cmd_help(self, event: AstrMessageEvent):
        """查看天气播报插件帮助信息"""
        yield event.plain_result(
            "🌤 每日天气播报插件 帮助\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "📌 地区管理：\n"
            "  /weather_set_area 省份 城市  — 设置唯一地区（覆盖）\n"
            "  /weather_add_area 省份 城市  — 追加地区\n"
            "  /weather_remove_area 省份 城市 — 删除地区\n"
            "  /weather_list               — 查看地区列表\n"
            "\n"
            "📌 播报控制：\n"
            "  /weather_set_target  — 设置当前会话为播报目标\n"
            "  /weather_enable      — 开启定时播报\n"
            "  /weather_disable     — 关闭定时播报\n"
            "  /weather_now         — 立即获取天气\n"
            "  /weather_status      — 查看配置状态\n"
            "\n"
            "💡 说明：\n"
            "  · 省份和城市需严格匹配（如：广东省 深圳市）\n"
            "  · 每日 08:00 自动播报，一个地区一条消息\n"
            "  · 仅管理员可进行配置操作"
        )

    # ================================================================
    # 定时任务：每日 8:00 播报
    # ================================================================
    async def _daily_loop(self):
        """后台定时循环，每天 08:00 逐地区发送天气消息。"""
        while True:
            wait = self._seconds_until(8, 0)
            logger.info(f"[daily_weather] 距下次播报还有 {wait:.0f} 秒。")
            await asyncio.sleep(wait)

            try:
                if not self.config.get("enabled", True):
                    logger.info("[daily_weather] 播报已关闭，跳过。")
                    continue

                areas = self.config.get("areas") or []
                if not areas:
                    logger.warning("[daily_weather] 未配置地区，跳过今日播报。")
                    continue

                target_session = self.config.get("target_session", "")
                if not target_session:
                    logger.warning("[daily_weather] 未设置 target_session，无法自动播报。")
                    continue

                success_count = 0
                for area in areas:
                    report = await self._build_report(area)
                    if not report:
                        logger.warning(
                            f"[daily_weather] 天气获取失败：{area.get('province', '')} {area.get('city', '')}"
                        )
                        continue

                    try:
                        chain = MessageChain().message(report)
                        await self.context.send_message(target_session, chain)
                        success_count += 1
                    except Exception as e:
                        logger.warning(f"[daily_weather] 消息发送失败: {e}")

                    # 一个地区一条消息，间隔避免风控
                    await asyncio.sleep(1.0)

                logger.info(
                    f"[daily_weather] 今日播报完成：{success_count}/{len(areas)} 条成功。"
                )

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception(f"[daily_weather] 定时播报异常: {e}")

            # 防止极端情况下短时间重复触发
            await asyncio.sleep(2)

    def _seconds_until(self, hour: int, minute: int) -> float:
        """计算距下一个 hour:minute 的秒数。"""
        now = datetime.now(self.tz)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return max((target - now).total_seconds(), 1.0)

    # ================================================================
    # 天气数据构建
    # ================================================================
    async def _build_report(self, area: Dict[str, Any]) -> Optional[str]:
        """为指定地区构建天气播报文本。"""
        province = str(area.get("province", "")).strip()
        city = str(area.get("city", "")).strip()
        lat = area.get("lat")
        lon = area.get("lon")

        if not province or not city:
            return None

        # 经纬度缺失时重新解析
        if lat is None or lon is None:
            geo = await asyncio.to_thread(self._geocode_strict, province, city)
            if not geo:
                return None
            lat, lon = geo["lat"], geo["lon"]

        weather = await asyncio.to_thread(self._fetch_weather, float(lat), float(lon))
        if not weather:
            return None

        desc = self._weather_desc(weather["code"])
        suggestion = self._outfit_suggestion(weather["t_min"], weather["t_max"], weather["code"])
        display = area.get("display") or f"{city} {province}"

        wind_info = ""
        if weather.get("wind_speed") is not None:
            wind_info = f"\n🌬 风速：{weather['wind_speed']} km/h"
        if weather.get("wind_dir") is not None:
            wind_info += f"（{self._wind_direction(weather['wind_dir'])}）"

        humidity_info = ""
        if weather.get("humidity") is not None:
            humidity_info = f"\n💧 相对湿度：{weather['humidity']}%"

        uv_info = ""
        if weather.get("uv_index") is not None:
            uv_info = f"\n☀️ 紫外线指数：{weather['uv_index']}（{self._uv_level(weather['uv_index'])}）"

        precip_info = ""
        if weather.get("precipitation") is not None and weather["precipitation"] > 0:
            precip_info = f"\n🌧 降水量：{weather['precipitation']} mm"

        return (
            f"🌤 【每日天气播报 08:00】\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📍 地区：{display}\n"
            f"📅 日期：{weather['date']}\n"
            f"🌡 天气：{desc}\n"
            f"🌡 温度：{weather['t_min']}℃ ~ {weather['t_max']}℃"
            f"{wind_info}"
            f"{humidity_info}"
            f"{uv_info}"
            f"{precip_info}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👔 穿搭建议：{suggestion}"
        )

    # ================================================================
    # 地理编码：严格省市匹配
    # ================================================================
    def _geocode_strict(self, province: str, city: str) -> Optional[Dict[str, Any]]:
        """
        通过 Open-Meteo Geocoding API 严格匹配：
        - item.name == city
        - item.admin1 == province
        - country ∈ {中国, China}
        """
        url = (
            "https://geocoding-api.open-meteo.com/v1/search"
            f"?name={quote(city)}&count=30&language=zh&format=json"
        )
        data = self._http_get_json(url)
        results = (data or {}).get("results") or []

        for item in results:
            name = str(item.get("name", "")).strip()
            admin1 = str(item.get("admin1", "")).strip()
            country = str(item.get("country", "")).strip()

            if name != city or admin1 != province:
                continue
            if country and country not in {"中国", "China"}:
                continue

            lat = item.get("latitude")
            lon = item.get("longitude")
            if lat is None or lon is None:
                continue

            display = " ".join(
                x for x in [item.get("name", city), item.get("admin1", province), country] if x
            ).strip()

            return {
                "province": province,
                "city": city,
                "display": display or f"{city} {province}",
                "lat": float(lat),
                "lon": float(lon),
            }

        return None

    # ================================================================
    # 天气 API 请求
    # ================================================================
    def _fetch_weather(self, lat: float, lon: float) -> Optional[Dict[str, Any]]:
        """调用 Open-Meteo API 获取今日天气数据（含风速/湿度/紫外线/降水）。"""
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            "&daily=weather_code,temperature_2m_max,temperature_2m_min"
            ",wind_speed_10m_max,wind_direction_10m_dominant"
            ",uv_index_max,precipitation_sum"
            "&hourly=relative_humidity_2m"
            "&timezone=Asia%2FShanghai&forecast_days=1"
        )
        data = self._http_get_json(url)
        if not data:
            return None

        daily = data.get("daily") or {}

        dates = daily.get("time") or []
        codes = daily.get("weather_code") or []
        t_maxs = daily.get("temperature_2m_max") or []
        t_mins = daily.get("temperature_2m_min") or []

        if not (dates and codes and t_maxs and t_mins):
            return None

        # 取白天平均湿度（8:00 ~ 18:00 共10小时）
        humidity = None
        hourly = data.get("hourly") or {}
        rh_list = hourly.get("relative_humidity_2m") or []
        if len(rh_list) >= 18:
            daytime = rh_list[8:18]
            humidity = round(sum(daytime) / len(daytime), 0)

        wind_speed = None
        wind_speeds = daily.get("wind_speed_10m_max") or []
        if wind_speeds:
            wind_speed = round(float(wind_speeds[0]), 1)

        wind_dir = None
        wind_dirs = daily.get("wind_direction_10m_dominant") or []
        if wind_dirs:
            wind_dir = int(wind_dirs[0])

        uv_index = None
        uv_vals = daily.get("uv_index_max") or []
        if uv_vals:
            uv_index = round(float(uv_vals[0]), 1)

        precipitation = None
        precip_vals = daily.get("precipitation_sum") or []
        if precip_vals:
            precipitation = round(float(precip_vals[0]), 1)

        return {
            "date": dates[0],
            "code": int(codes[0]),
            "t_max": round(float(t_maxs[0]), 1),
            "t_min": round(float(t_mins[0]), 1),
            "wind_speed": wind_speed,
            "wind_dir": wind_dir,
            "humidity": humidity,
            "uv_index": uv_index,
            "precipitation": precipitation,
        }

    def _http_get_json(self, url: str) -> Optional[Dict[str, Any]]:
        try:
            with urlopen(url, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            logger.warning(f"[daily_weather] HTTP 请求失败: {e}, url={url}")
            return None

    # ================================================================
    # 天气描述 & 穿搭建议
    # ================================================================
    _WEATHER_DESC: Dict[int, str] = {
        0: "☀️ 晴",
        1: "🌤 大部晴朗",
        2: "⛅ 局部多云",
        3: "☁️ 阴天",
        45: "🌫 雾",
        48: "🌫 雾凇",
        51: "🌦 小毛毛雨",
        53: "🌦 毛毛雨",
        55: "🌧 强毛毛雨",
        56: "🌧 冻毛毛雨",
        57: "🌧 强冻毛毛雨",
        61: "🌧 小雨",
        63: "🌧 中雨",
        65: "🌧 大雨",
        66: "🌧 冻雨",
        67: "🌧 强冻雨",
        71: "🌨 小雪",
        73: "🌨 中雪",
        75: "❄️ 大雪",
        77: "🧊 冰粒",
        80: "🌦 阵雨",
        81: "🌧 中等阵雨",
        82: "⛈ 强阵雨",
        85: "🌨 阵雪",
        86: "❄️ 强阵雪",
        95: "⛈ 雷暴",
        96: "⛈ 雷暴夹小冰雹",
        99: "⛈ 雷暴夹大冰雹",
    }

    def _weather_desc(self, code: int) -> str:
        return self._WEATHER_DESC.get(code, f"未知天气({code})")

    def _outfit_suggestion(self, t_min: float, t_max: float, code: int) -> str:
        """根据温度和天气状况给出穿搭建议。"""
        avg = (t_min + t_max) / 2

        # 基础温度建议
        if avg >= 33:
            base = "极端高温，建议穿轻薄透气的短袖/背心，注意防暑降温、及时补水。"
        elif avg >= 28:
            base = "天气炎热，短袖/速干衣为主，出门注意防晒（帽子、墨镜、防晒霜）。"
        elif avg >= 24:
            base = "温暖舒适，短袖即可，怕冷可备一件薄外套。"
        elif avg >= 20:
            base = "气温宜人，长袖T恤或薄衬衫，早晚可加一件薄外套。"
        elif avg >= 15:
            base = "微凉，建议穿薄卫衣/针织衫，搭配轻薄外套。"
        elif avg >= 10:
            base = "天气较凉，建议卫衣/毛衣 + 夹克外套，注意保暖。"
        elif avg >= 5:
            base = "天冷，建议穿厚毛衣 + 厚外套/大衣，围巾手套备上。"
        elif avg >= 0:
            base = "寒冷，建议羽绒服/厚棉服，做好全面保暖（帽子、围巾、手套）。"
        else:
            base = "极寒天气！羽绒服/厚棉服必备，多层穿搭，减少皮肤暴露。"

        # 温差提醒
        diff = t_max - t_min
        if diff >= 15:
            base += "\n⚠️ 昼夜温差极大（{}℃），注意随身携带外套。".format(round(diff, 1))
        elif diff >= 10:
            base += "\n💡 昼夜温差较大（{}℃），建议洋葱式穿搭。".format(round(diff, 1))

        # 天气特殊情况
        rain_codes = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82}
        snow_codes = {71, 73, 75, 77, 85, 86}
        storm_codes = {95, 96, 99}
        fog_codes = {45, 48}

        if code in rain_codes:
            base += "\n🌂 有降水，记得带伞，穿防水/防滑鞋。"
        elif code in snow_codes:
            base += "\n🧤 有降雪，穿防水保暖鞋，注意路面湿滑。"
        elif code in storm_codes:
            base += "\n⚡ 有雷暴，尽量减少户外活动，注意安全。"
        elif code in fog_codes:
            base += "\n🌫 有雾，出行注意安全，驾车开雾灯。"

        return base

    def _wind_direction(self, degrees: int) -> str:
        """将风向角度转为方位。"""
        dirs = ["北风", "东北风", "东风", "东南风", "南风", "西南风", "西风", "西北风"]
        idx = round(degrees / 45) % 8
        return dirs[idx]

    def _uv_level(self, index: float) -> str:
        """紫外线等级描述。"""
        if index <= 2:
            return "低，无需特别防护"
        elif index <= 5:
            return "中等，建议涂防晒"
        elif index <= 7:
            return "高，需做好防晒"
        elif index <= 10:
            return "很高，尽量避免户外暴晒"
        else:
            return "极高，必须严格防晒"

    # ================================================================
    # 会话 & 消息辅助
    # ================================================================
    def _get_session_str(self, event: AstrMessageEvent) -> str:
        """获取 unified_msg_origin 作为消息推送目标。"""
        umo = getattr(event, "unified_msg_origin", None)
        if umo and str(umo).strip():
            return str(umo).strip()

        session = getattr(event, "session", None)
        if session is not None:
            s = str(session).strip()
            if s:
                return s

        return ""

    def _auto_save_session(self, event: AstrMessageEvent):
        """自动记录当前会话为播报目标（仅在未设置时）。"""
        if not self.config.get("target_session"):
            session_str = self._get_session_str(event)
            if session_str:
                self.config["target_session"] = session_str

    # ================================================================
    # 地区列表辅助
    # ================================================================
    def _find_area_index(self, areas: List[Dict[str, Any]], province: str, city: str) -> int:
        for i, area in enumerate(areas):
            if area.get("province") == province and area.get("city") == city:
                return i
        return -1

    # ================================================================
    # 配置持久化
    # ================================================================
    def _load_config(self):
        if not os.path.exists(self.config_path):
            self._save_config()
            return

        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.config.update(data)
        except Exception as e:
            logger.warning(f"[daily_weather] 读取配置失败: {e}")
            return

        # 兼容旧版 target_id → target_session
        if self.config.get("target_id") and not self.config.get("target_session"):
            self.config["target_session"] = self.config.pop("target_id")

        # 规范化地区列表
        raw_areas = self.config.get("areas")
        if not isinstance(raw_areas, list):
            raw_areas = []

        normalized: List[Dict[str, Any]] = []
        for item in raw_areas:
            if not isinstance(item, dict):
                continue
            province = str(item.get("province", "")).strip()
            city = str(item.get("city", "")).strip()
            if not province or not city:
                continue

            lat = item.get("lat")
            lon = item.get("lon")
            try:
                lat = float(lat) if lat is not None else None
                lon = float(lon) if lon is not None else None
            except (ValueError, TypeError):
                lat, lon = None, None

            normalized.append({
                "province": province,
                "city": city,
                "display": str(item.get("display", "")).strip() or f"{city} {province}",
                "lat": lat,
                "lon": lon,
            })
        self.config["areas"] = normalized

        # 兼容旧版单 area 字段
        legacy = str(self.config.get("area", "")).strip()
        if legacy and not normalized:
            logger.warning(
                "[daily_weather] 检测到旧版 area 配置，请使用 /weather_set_area 省份 城市 重新设置。"
            )

    def _save_config(self):
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"[daily_weather] 保存配置失败: {e}")
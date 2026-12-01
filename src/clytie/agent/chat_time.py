from datetime import timedelta


def current_time_line(clock):
    local = clock.now().astimezone(clock.local_tz)
    weekday = "一二三四五六日"[local.weekday()]
    return f"现在是 {local:%Y-%m-%d} 周{weekday} {local:%H:%M}。"


def history_stamp(at, previous, zone, *, historical=False):
    if historical:
        return f"[{at.astimezone(zone):%Y-%m-%d %H:%M:%S}] "
    if previous is None or abs(at - previous) >= timedelta(minutes=5):
        return f"[{at.astimezone(zone):%m-%d %H:%M}] "
    return ""

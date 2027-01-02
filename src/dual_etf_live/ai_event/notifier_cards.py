"""Allowlisted operational messages; no external article text or order IDs."""
import re

from ..notifier import _cards


def build_event_card(code,event_id):
    code = {'THESIS_REVERSAL_CLOSED':'反向模拟仓已平','THESIS_REVERSAL_PENDING':'反向模拟仓待平'}.get(code,code)
    critical = code in ('RECONCILIATION_REQUIRED','PARTIAL_FILL_UNVERIFIED','OVERDUE_OUTSIDE_RTH','EXTENDED_HOURS_STOP_BREACH')
    return _cards('AI 短线 · '+('需核对保护与实仓' if critical else '状态更新'), 'red' if critical else 'blue',
                  [f'状态：`{code}` · 事件：`{event_id[:12]}`', '请在独立页面核对；不影响原双策略开关。'])


def build_ai_live_switch_card(enabled):
    return _cards('AI 短线 · '+('允许实盘入场检查' if enabled else '关闭新实盘入场'), 'yellow',
                  ['仅影响 AI 短线。保护与对账仍需保持运行；本操作不会提交订单。'])


def _radar_card_text(value, limit=220):
    # Model text is untrusted. Keep it out of markdown links, tags and mentions.
    if not isinstance(value, str):
        return ''
    value = ''.join(char if char.isprintable() else ' ' for char in value[:limit * 3])
    return ' '.join(value.translate(str.maketrans('', '', '<>[]()`*_~#!&\\:@')).split())[:limit]


def _radar_names(items):
    return '、'.join(dict.fromkeys(item for item in list(items)[:15]
                    if isinstance(item, str) and re.fullmatch(r'[A-Z][A-Z0-9]{0,8}(?:[.-][A-Z0-9]{1,5})?', item)))


def build_radar_risk_card(alert, hold_off_symbols):
    alert = alert if isinstance(alert, dict) else {}
    level = alert.get('level')
    headline = _radar_card_text(alert.get('headline')) or '请在雷达页面核对'
    detail = _radar_card_text(alert.get('detail'), 420)
    action = _radar_card_text(alert.get('affected_action'))
    symbols = _radar_names(hold_off_symbols or ())
    blocks = [headline]
    if detail:
        blocks.append(detail)
    if action or symbols:
        blocks.append(' · '.join(part for part in (action, f'暂缓观察：{symbols}' if symbols else '') if part))
    return _cards('AI 语义雷达 · 主要风险', 'red' if level in ('HIGH', 'CRITICAL', 'MAJOR') else 'yellow',
                  blocks, '纯研判，不下单。引用匹配不代表独立核实；出处与时效请在雷达页面核对。')


def build_radar_trend_change_card(trend_changes, scan_summary):
    changes = trend_changes if isinstance(trend_changes, dict) else {}
    labels = {'added_bull': '新进多头排列', 'added_bear': '新进空头排列',
              'exited_bull': '退出多头排列', 'exited_bear': '退出空头排列'}
    blocks = [f'{label}：{names}' for key, label in labels.items() if (names := _radar_names(changes.get(key) or ()))]
    summary = _radar_card_text(scan_summary, 360)
    if summary:
        blocks.append(summary)
    return _cards('AI 语义雷达 · 4H 趋势变化', 'blue', blocks or ['暂无新增变化。'],
                  '纯研判，不下单。技术排列只供观察，请结合行情时效与来源。')

"""Allowlisted operational messages; no external article text or order IDs."""
from ..notifier import _cards


def build_event_card(code,event_id):
    code = {'THESIS_REVERSAL_CLOSED':'反向模拟仓已平','THESIS_REVERSAL_PENDING':'反向模拟仓待平'}.get(code,code)
    critical = code in ('RECONCILIATION_REQUIRED','PARTIAL_FILL_UNVERIFIED','OVERDUE_OUTSIDE_RTH','EXTENDED_HOURS_STOP_BREACH')
    return _cards('AI 短线 · '+('需核对保护与实仓' if critical else '状态更新'), 'red' if critical else 'blue',
                  [f'状态：`{code}` · 事件：`{event_id[:12]}`', '请在独立页面核对；不影响原双策略开关。'])


def build_ai_live_switch_card(enabled):
    return _cards('AI 短线 · '+('允许实盘入场检查' if enabled else '关闭新实盘入场'), 'yellow',
                  ['仅影响 AI 短线。保护与对账仍需保持运行；本操作不会提交订单。'])

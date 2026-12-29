"""合成屋视觉确认参数；次数是重查上限，不是必须等满的固定延迟。"""

POLL_INTERVAL = .04
PLACEMENT_TIMEOUT = 1.0
# 放卡后槽位可能延迟超过一秒才更新，只延长逐张入槽确认，不重复点击。
CARD_PLACEMENT_TIMEOUT = 2.0
PROMPT_CHECKS = 13
# 服务器已接收请求后的处理可能较慢；寻找提示与等待处理结束不能共用短配额。
PROCESSING_CHECKS = 133
RESULT_CHECKS = 10
RESULT_SETTLE_DELAY = .02
VIEW_TIMEOUT = 3.0
PAGE_TIMEOUT = 5.0

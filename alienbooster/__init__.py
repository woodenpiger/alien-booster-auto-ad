"""外星仔加速器 · 自动刷时长 v3

与 v2 的核心差异（基于 2026-11-25 实机抓包 + logcat 时序还原）：
  1. 奖励到账的**唯一权威信号**是 logcat 里的 ``showBeiZiRewardedVideoAd onReward()``，
     实测在 ``onAdShown`` 之后 15.7~16.9 秒触发；
  2. 穿山甲 ``/api/ad/union/mediation/reward_video/reward/`` 校验请求比 ``onReward`` 早约 0.4s；
  3. 旧版把「挽留窗出现」当成到账，实测**早 5~6 秒**，会丢奖励 —— v3 绝不在 onReward 前退出；
  4. 客户端不发「领取奖励」请求：奖励由广告平台 SSV 服务端回调发放，
     客户端只在回主页时调 ``/v2/account/remain/duration`` 读余额（protobuf field 1 = 秒数）。
"""

__version__ = "3.0.0"

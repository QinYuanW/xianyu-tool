"""标题相关性闸门的离线回归。

用例全部来自 2026-10-28 那一轮真实搜索结果：搜「数字人接口」，闲鱼把
三国全面战争、Mastercam SDK、麦序机器人源码一起塞进列表，6 条里 4 条
跟关键词毫无关系，却被逐条点开发了招呼。

跑法：python tools/probe_title_gate.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xianyu.auto import title_relevant  # noqa: E402

CASES = [
    # (关键词, 标题, 期望相关, 备注)
    ("数字人接口", "2026数字IC验证20多个实战项目｜含AXI/APB/CP", False,
     "含「数字」但不是「数字人」——3 字窗口的关键用例"),
    ("数字人接口", "M2EX日月三国全面战争 更新261028LOCK1", False, "同属软件类目，纯无关"),
    ("数字人接口", "Mastercam SDK资源分享 Mastercam2022", False, "同上"),
    ("数字人接口", "软件资源分享，可二次开发 麦序机器人源码！可以二次开", False,
     "含「机器人」但不是「数字人」"),
    ("数字人接口", "智能AI数字人口播本地生成工具软件 一键安装，一张图", True, "命中「数字人」"),
    ("数字人接口", "HeyGem数字人最新Onnx优化版,网盘秒发货", True, "命中「数字人」"),
    ("数字人接口", "抖音直播数字人 接口对接文档 可定制", True, "两个词都命中"),
    ("数字人 接口", "AI数字人源码 支持二次开发", True, "空格切词后命中「数字人」"),
    ("数字人|接口", "企业微信接口开发 报价私聊", True, "竖线切词后命中「接口」"),

    ("iPhone 13 128G", "iPhone 13 128G 国行 深空灰 电池92", True, "英文整词"),
    ("iPhone 13 128G", "苹果 13 128G 国行 无锁", True, "只命中 13/128G 也算相关"),
    ("iPhone 13 128G", "戴森吹风机 HD15 国行", False, "完全不沾边"),

    ("戴森吹风机", "戴森 HD15 吹风机 国行 未拆封", True, "滑窗命中「吹风机」"),
    ("戴森吹风机", "戴森吸尘器 V12 全套", False, "同品牌不同品类"),
    ("戴森吹风机", "吹风机 高速负离子 平价", True, "命中「吹风机」"),

    ("接口", "支付接口文档 + 回调示例", True, "两字词整词匹配"),
    ("接口", "全新 iPhone 15 未拆封", False, "两字词不误放"),

    ("", "任何标题都放行", True, "空关键词不过滤"),
    ("数字人接口", "", True, "空标题判不了，放行"),
]


def main() -> int:
    bad = 0
    for kw, title, want, note in CASES:
        got = title_relevant(title, kw)
        ok = got == want
        bad += 0 if ok else 1
        mark = "✓" if ok else "✗"
        print(f"{mark} kw={kw!r:16s} 期望={'相关' if want else '跳过'} "
              f"实际={'相关' if got else '跳过'}｜{title[:30]!r}｜{note}")
    print(f"\n{len(CASES) - bad}/{len(CASES)} 通过")
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())

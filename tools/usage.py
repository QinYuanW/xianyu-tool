"""run.bat 的使用说明（中文放这里打印，避免 .bat 文件里出现 UTF-8 中文导致 cmd 行解析错位）。"""
USAGE = """
用法:  run.bat 命令 [参数]

  run.bat web                打开网页控制台（推荐）：填条件、点开始、看日志
  run.bat auto -k 关键词      全自动：搜索→筛选→逐条进→没聊过就发
  run.bat stats              生成触达看板：打过招呼的卖家与商品统计（一张 html）
  run.bat status             只看登录态：cookie 在不在、页面认不认（不扫码）
  run.bat login              扫码登录一次（登录态存到 .state/profile，长期复用）
  run.bat sync-im            把消息页的历史会话导入本地库（标记「已聊过」的卖家）
                             只填不发试跑时点开的空会话会被自动排除，不算聊过
  run.bat debug -k 关键词     导出检索页 DOM 现场，检查选择器是否命中
  run.bat collect            只检索、筛选、出报告，不碰聊天
  run.bat run                检索 + 话术草稿 + 人工确认后发送

两条路线，别混着用：
  web    在网页上勾筛选条件（价格/排序/时间/个人闲置…），工具去操作闲鱼
         自己的筛选控件，然后逐条点进去发送。不写代码，日常用这个。
  auto   同样的流程，但条件写在命令行参数里。适合放进批处理定时跑。

auto 常用参数：
  --price 1200-1400      价格区间（交给闲鱼自己的输入框）
  --sort 最新            综合|最近活跃|距离最近|信用排序
  --time 3天内           最新|1天内|3天内|7天内|14天内
  --order 价格从低到高    或 价格从高到低
  --checks 个人闲置,包邮  可逗号分隔多个
  --limit 3              本次最多发 3 条
  --scan 30              本次最多查看 30 个商品
  --dry-run              只填话术不发送（第一次务必先跑这个）
                         试跑观察模式：填完停留 2 秒给你看清，然后自动返回列表
                         进下一条，两条之间只等 3-6 秒（真发是 10 秒）
  --hold 2               试跑时填完在聊天页停留几秒，默认取 auto.draft_hold_sec
  --interval 10          两条消息之间的固定等待秒数（不吃 config 的 min/max 区间）
                         网页控制台里也有同样的输入框
  --no-seller-dedup      关掉卖家去重：只按商品走，同卖家多个商品各发一次
                         （默认是去重的，同一个卖家只打扰一次）

建议顺序:  status -> login -> sync-im -> (web 或 auto) -> stats

  status  先看登录态还活着没，掉线就直接 login，别白跑
  login   扫码，成功后会二次验证页面真的登录了
  sync-im 关键一步！把「你手动聊过的卖家」全导进来。
          不跑它，工具只记得自己发过谁，你以前在 App 里聊过的人会被重复打扰。
          反过来它也懂得排除：只填不发时点开「聊一聊」建的会话字都没发，
          不会被算成聊过，否则试跑一遍就把那批卖家白锁了。
  web     打开 http://127.0.0.1:8777 ，第一次先勾「只填不发」看效果
  auto    确认话术和选品没问题后，去掉 --dry-run 真发
  unmark  把点名的卖家放回「未触达」，下次可以重新打招呼。
          典型场景：你手动点开「聊一聊」看了看、一个字没发，下次 sync-im
          会把它算成已聊过，那个卖家就再也不发了。用这条救回来：
            run.bat unmark 2217132380838
            run.bat unmark 2217132380838 2208931433105
          有真实发送流水的卖家默认会被跳过（防手滑），确实要清就加 --force
  stats   跑几轮之后回来看：谁被打过招呼、哪件商品发过、哪些只填没发。
          不需要开浏览器、不需要登录，直接读当前账号的库
          （.state/accounts/<账号ID>/xianyu.db；单账号模式是 .state/xianyu.db）。

多账号：
  每个闲鱼账号一套独立的登录态 + 独立的去重库，换号不会串数据。
  第一次登录核验成功后，老库会自动复制进 .state/accounts/<账号ID>/。
  想退回「所有号共用一份数据」，把 config.yaml 里 accounts.enabled 改 false。

stats 参数：
  run.bat stats --open       生成后自动用浏览器打开
  run.bat stats --days 30    趋势图看最近 30 天（默认 14 天）
  网页控制台里也可以直接看：「本次结果」卡片右上角「触达看板 →」，数据是实时的

安全开关：
  config.yaml 里 outreach.auto_send_ack 必须为 true，auto 才允许真发送。
  outreach.require_manual_confirm 只管 run 子命令的人工闸门，和 auto 无关。
"""

if __name__ == "__main__":
    print(USAGE)

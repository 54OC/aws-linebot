from flask import Flask, request
import requests
import os
import random
import re
import csv
import json
from urllib.parse import parse_qs

app = Flask(__name__)

# LINE 設定
CHANNEL_ACCESS_TOKEN = os.environ.get('CHANNEL_ACCESS_TOKEN')
CHANNEL_SECRET = os.environ.get('CHANNEL_SECRET')
LINE_REPLY_URL = 'https://api.line.me/v2/bot/message/reply'

# 🎨 莫蘭迪配色（更柔和的版本）
COLORS = {
    'primary': '#9CAF88',      # 柔和橄欖綠
    'secondary': '#C9B8A8',    # 溫潤米褐
    'accent': '#A8B5C0',       # 淺霧藍
    'text_dark': '#5A5A5A',    # 深灰
    'text_light': '#8B8B8B',   # 中灰
    'bg_header': '#F5F3F0',    # 米白背景
    'success': '#88B8A8',      # 淺綠
    'error': '#C8A8A8',        # 淺粉紅
}

# 全域題庫
QUESTIONS = {'SAA': [], 'SAP': []}

# 使用者作答進度
# USER_STATE[userId][(cat, lang)] = {'mode': 'seq'|'rand', 'ptr': int, 'deck': [idx,...]}
# 若環境變數 UPSTASH_REDIS_REST_URL 與 UPSTASH_REDIS_REST_TOKEN 有設定，
# 進度會同步存到 Upstash Redis 永久保存；未設定時只存記憶體（服務重啟會遺失）。
USER_STATE = {}
_REDIS_URL = os.environ.get('UPSTASH_REDIS_REST_URL', '')
_REDIS_TOKEN = os.environ.get('UPSTASH_REDIS_REST_TOKEN', '')

def _redis_cmd(*cmd):
    if not (_REDIS_URL and _REDIS_TOKEN):
        return None
    try:
        r = requests.post(_REDIS_URL,
                          headers={'Authorization': f'Bearer {_REDIS_TOKEN}'},
                          json=list(cmd), timeout=5)
        return r.json().get('result')
    except Exception:
        return None

def get_user_state(user_id):
    """取得使用者進度（記憶體沒有時先從 Redis 載入）"""
    if user_id not in USER_STATE:
        state = {}
        raw = _redis_cmd('GET', f'awslinebot:state:{user_id}')
        if raw:
            try:
                for k, v in json.loads(raw).items():
                    cat, lang = k.split('|', 1)
                    state[(cat, lang)] = v
            except Exception:
                state = {}
        USER_STATE[user_id] = state
    return USER_STATE[user_id]

def save_user_state(user_id):
    """把使用者進度同步寫回 Redis（未設定 Redis 時略過）"""
    if user_id in USER_STATE:
        data = {f'{cat}|{lang}': v for (cat, lang), v in USER_STATE[user_id].items()}
        _redis_cmd('SET', f'awslinebot:state:{user_id}', json.dumps(data, ensure_ascii=False))

def clear_user_state(user_id):
    USER_STATE.pop(user_id, None)
    _redis_cmd('DEL', f'awslinebot:state:{user_id}')

OPTION_LETTERS = ['A', 'B', 'C', 'D', 'E', 'F']

# 選項標記：A. / A) / A、 / A: / A： / (A) / （A）
_MARKER_RE = re.compile(
    r'(?:^|(?<=\s))([A-F])(?:[.、:：)]|[）)])'
    r'|[（(]([A-F])[）)]'
)

def parse_options(raw_text):
    """解析選項（支援 A–F、跨行內容；只回傳非空選項）"""
    opts = {}
    if not raw_text or raw_text == 'None':
        return opts

    text = str(raw_text)

    # 找出所有候選標記，再依 A→B→C… 的預期順序篩選，避免內文誤判
    candidates = []
    for m in _MARKER_RE.finditer(text):
        char = m.group(1) or m.group(2)
        candidates.append((m.start(), m.end(), char))

    markers = []
    expected = 0  # OPTION_LETTERS 的索引
    for start, end, char in candidates:
        if expected < len(OPTION_LETTERS) and char == OPTION_LETTERS[expected]:
            markers.append((start, end, char))
            expected += 1

    for i, (start, end, char) in enumerate(markers):
        seg_end = markers[i + 1][0] if i + 1 < len(markers) else len(text)
        content = ' '.join(text[end:seg_end].split())  # 跨行合併並清理多餘空白
        if content:
            opts[char] = content

    return opts

def load_from_csv():
    """從 CSV 載入題庫"""
    files = {
        'SAA': 'AWS_SAA_繁體中文版.csv',
        'SAP': 'AWS_SAP_繁體中文版.csv'
    }
    
    print("\n" + "="*60)
    print("📚 開始載入題庫...")
    print("="*60)
    
    for cat, filename in files.items():
        if not os.path.exists(filename):
            print(f"⚠️  找不到檔案: {filename}")
            continue
        
        try:
            with open(filename, 'r', encoding='utf-8-sig') as f:
                reader = csv.DictReader(f)
                count = 0
                skipped = []

                for row in reader:
                    # 至少要有一種語言的題目
                    if row.get('題目(英)') or row.get('題目(中)'):
                        # 正確答案存完整集合（支援多選，如 AD / A,D / A C）
                        raw_ans = (row.get('正確答案', '') or '').strip().upper()
                        ans = ''.join(sorted(set(re.findall(r'[A-F]', raw_ans))))

                        q_data = {
                            'qid': (row.get('題號', '') or '').strip(),
                            'q_cn': row.get('題目(中)', '').strip(),
                            'q_en': row.get('題目(英)', '').strip(),
                            'ans': ans,
                            'exp_cn': (row.get('解析(中)', '').strip() or
                                      row.get('專業解析', '').strip() or
                                      row.get('答案備註', '').strip() or
                                      "暫無解析"),
                            'exp_en': (row.get('解析(英)', '').strip() or
                                      row.get('答案備註', '').strip() or
                                      "No explanation available"),
                            'opts_cn': parse_options(row.get('選項(中)', '')),
                            'opts_en': parse_options(row.get('選項(英)', ''))
                        }

                        # 驗證：該語言題幹存在、非空選項 ≥ 4、答案字母 ⊆ 選項集合
                        def _valid(q_text, opts):
                            return (bool(q_text) and len(opts) >= 4 and bool(ans)
                                    and set(ans) <= set(opts.keys()))

                        has_cn = _valid(q_data['q_cn'], q_data['opts_cn'])
                        has_en = _valid(q_data['q_en'], q_data['opts_en'])

                        if has_cn or has_en:
                            QUESTIONS[cat].append(q_data)
                            count += 1
                        else:
                            skipped.append(q_data['qid'] or '(無題號)')

                print(f"✅ {cat}: 成功載入 {count} 題")
                if skipped:
                    print(f"⚠️  {cat}: 跳過 {len(skipped)} 題（資料不合格）: {', '.join(skipped)}")
                
        except Exception as e:
            print(f"❌ {cat} 載入失敗: {e}")
    
    total = len(QUESTIONS['SAA']) + len(QUESTIONS['SAP'])
    print(f"\n📊 總計: {total} 題")
    print("="*60 + "\n")

load_from_csv()

def send_line(reply_token, messages):
    """發送 LINE 訊息"""
    headers = {
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {CHANNEL_ACCESS_TOKEN}'
    }
    payload = {'replyToken': reply_token, 'messages': messages}
    response = requests.post(LINE_REPLY_URL, headers=headers, json=payload)
    if response.status_code != 200:
        print(f"❌ LINE API 錯誤: {response.status_code}")

# ==================== Flex Message UI ====================

def welcome_flex():
    """歡迎畫面（含首次使用提示）"""
    return {
        "type": "flex",
        "altText": "AWS 證照練習助手",
        "contents": {
            "type": "bubble",
            "size": "mega",
            "header": {
                "type": "box",
                "layout": "vertical",
                "contents": [{
                    "type": "text",
                    "text": "AWS 證照練習助手",
                    "weight": "bold",
                    "color": COLORS['text_dark'],
                    "size": "xl",
                    "align": "center"
                }],
                "backgroundColor": COLORS['bg_header'],
                "paddingAll": "20px"
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "md",
                "contents": [
                    {
                        "type": "text",
                        "text": "選擇考試科目",
                        "weight": "bold",
                        "size": "lg",
                        "color": COLORS['text_dark']
                    },
                    {
                        "type": "box",
                        "layout": "vertical",
                        "spacing": "sm",
                        "margin": "md",
                        "contents": [
                            {
                                "type": "box",
                                "layout": "horizontal",
                                "spacing": "sm",
                                "contents": [
                                    {
                                        "type": "text",
                                        "text": "📘",
                                        "size": "md",
                                        "flex": 0
                                    },
                                    {
                                        "type": "text",
                                        "text": f"SAA 助理架構師｜{len(QUESTIONS['SAA'])} 題",
                                        "size": "sm",
                                        "color": COLORS['text_light'],
                                        "flex": 1
                                    }
                                ]
                            },
                            {
                                "type": "box",
                                "layout": "horizontal",
                                "spacing": "sm",
                                "contents": [
                                    {
                                        "type": "text",
                                        "text": "📗",
                                        "size": "md",
                                        "flex": 0
                                    },
                                    {
                                        "type": "text",
                                        "text": f"SAP 專業架構師｜{len(QUESTIONS['SAP'])} 題",
                                        "size": "sm",
                                        "color": COLORS['text_light'],
                                        "flex": 1
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        "type": "separator",
                        "margin": "lg"
                    },
                    {
                        "type": "box",
                        "layout": "vertical",
                        "margin": "lg",
                        "spacing": "sm",
                        "contents": [
                            {
                                "type": "text",
                                "text": "💡 貼心提醒",
                                "size": "xs",
                                "color": COLORS['text_dark'],
                                "weight": "bold"
                            },
                            {
                                "type": "text",
                                "text": "本服務部署於免費雲端平台，首次開啟可能需要 15 秒熱機時間，若無反應請稍候片刻再試。",
                                "size": "xxs",
                                "color": COLORS['text_light'],
                                "wrap": True,
                                "margin": "sm"
                            },
                            {
                                "type": "text",
                                "text": "💬 隨時傳送任意訊息可返回主選單",
                                "size": "xxs",
                                "color": COLORS['accent'],
                                "wrap": True,
                                "margin": "xs"
                            }
                        ]
                    }
                ]
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": COLORS['primary'],
                        "action": {
                            "type": "postback",
                            "label": "📘 SAA 助理架構師",
                            "data": "menu=lang&type=SAA"
                        },
                        "height": "sm"
                    },
                    {
                        "type": "button",
                        "style": "primary",
                        "color": COLORS['secondary'],
                        "action": {
                            "type": "postback",
                            "label": "📗 SAP 專業架構師",
                            "data": "menu=lang&type=SAP"
                        },
                        "height": "sm"
                    }
                ]
            }
        }
    }

def lang_select_flex(exam_type):
    """語言選擇畫面"""
    exam_name = {
        'SAA': 'Solutions Architect Associate',
        'SAP': 'Solutions Architect Professional'
    }
    
    return {
        "type": "flex",
        "altText": "選擇語言",
        "contents": {
            "type": "bubble",
            "header": {
                "type": "box",
                "layout": "vertical",
                "contents": [{
                    "type": "text",
                    "text": exam_name[exam_type],
                    "weight": "bold",
                    "color": COLORS['text_dark'],
                    "size": "md",
                    "wrap": True
                }],
                "backgroundColor": COLORS['bg_header']
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "text",
                        "text": f"📚 題庫共 {len(QUESTIONS[exam_type])} 題",
                        "size": "sm",
                        "color": COLORS['text_light']
                    },
                    {
                        "type": "separator",
                        "margin": "md"
                    },
                    {
                        "type": "text",
                        "text": "請選擇答題語言",
                        "margin": "md",
                        "color": COLORS['text_dark'],
                        "size": "sm"
                    }
                ]
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": COLORS['primary'],
                        "action": {
                            "type": "postback",
                            "label": "🇹🇼 繁體中文",
                            "data": f"menu=mode&lang=cn&type={exam_type}"
                        },
                        "height": "sm"
                    },
                    {
                        "type": "button",
                        "style": "primary",
                        "color": COLORS['accent'],
                        "action": {
                            "type": "postback",
                            "label": "🇺🇸 English",
                            "data": f"menu=mode&lang=en&type={exam_type}"
                        },
                        "height": "sm"
                    }
                ]
            }
        }
    }

def mode_select_flex(cat, lang):
    """模式選擇畫面（順序／隨機／重設進度）"""
    cn = (lang == 'cn')
    return {
        "type": "flex",
        "altText": "選擇作答模式" if cn else "Choose mode",
        "contents": {
            "type": "bubble",
            "header": {
                "type": "box",
                "layout": "vertical",
                "contents": [{
                    "type": "text",
                    "text": f"AWS {cat}｜{'繁體中文' if cn else 'English'}",
                    "weight": "bold",
                    "color": COLORS['text_dark'],
                    "size": "md",
                    "wrap": True
                }],
                "backgroundColor": COLORS['bg_header']
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "text",
                        "text": "請選擇作答模式" if cn else "Choose a mode",
                        "color": COLORS['text_dark'],
                        "size": "sm"
                    },
                    {
                        "type": "text",
                        "text": ("順序模式會記住進度，下次接著做；隨機模式整組題目不重複出完才重洗。"
                                 if cn else
                                 "Sequential remembers your progress; Random shuffles the full deck without repeats."),
                        "color": COLORS['text_light'],
                        "size": "xs",
                        "wrap": True,
                        "margin": "md"
                    }
                ]
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": COLORS['primary'],
                        "action": {
                            "type": "postback",
                            "label": "🔢 順序做題" if cn else "🔢 Sequential",
                            "data": f"action=start&mode=seq&lang={lang}&type={cat}"
                        },
                        "height": "sm"
                    },
                    {
                        "type": "button",
                        "style": "primary",
                        "color": COLORS['accent'],
                        "action": {
                            "type": "postback",
                            "label": "🔀 隨機做題" if cn else "🔀 Random",
                            "data": f"action=start&mode=rand&lang={lang}&type={cat}"
                        },
                        "height": "sm"
                    },
                    {
                        "type": "button",
                        "style": "secondary",
                        "action": {
                            "type": "postback",
                            "label": "🔄 重設進度" if cn else "🔄 Reset progress",
                            "data": f"menu=reset&lang={lang}&type={cat}"
                        },
                        "height": "sm"
                    }
                ]
            }
        }
    }

def question_flex(cat, lang, idx, selected='', progress=''):
    """題目顯示畫面（支援 A–F 選項與多選題 toggle）"""
    q = QUESTIONS[cat][idx]
    title = q['q_cn'] if (lang == 'cn' and q['q_cn']) else q['q_en']
    opts = q['opts_cn'] if (lang == 'cn' and q['opts_cn']) else q['opts_en']
    letters = [c for c in OPTION_LETTERS if opts.get(c)]
    is_multi = len(q['ans']) > 1

    # 選項內容（關鍵：使用 wrap 防止文字被截斷）
    opt_contents = []
    for char in letters:
        opt_contents.append({
            "type": "box",
            "layout": "horizontal",
            "spacing": "sm",
            "margin": "md",
            "contents": [
                {
                    "type": "text",
                    "text": f"{char}.",
                    "size": "sm",
                    "color": COLORS['primary'],
                    "weight": "bold",
                    "flex": 0
                },
                {
                    "type": "text",
                    "text": opts[char],
                    "size": "sm",
                    "color": COLORS['text_dark'],
                    "wrap": True,
                    "flex": 1
                }
            ]
        })

    body_contents = [
        {
            "type": "text",
            "text": title,
            "wrap": True,
            "weight": "bold",
            "size": "md",
            "color": COLORS['text_dark']
        },
        {
            "type": "separator",
            "margin": "lg"
        },
        {
            "type": "box",
            "layout": "vertical",
            "contents": opt_contents
        }
    ]

    if is_multi:
        need = len(q['ans'])
        hint = (f"📝 多選題：請選 {need} 個答案" if lang == 'cn'
                else f"📝 Multiple answers: choose {need}")
        chosen = '、'.join(selected) if selected else ('（尚未選擇）' if lang == 'cn' else '(none yet)')
        body_contents.append({
            "type": "text",
            "text": f"{hint}\n{'已選' if lang == 'cn' else 'Selected'}: {chosen}",
            "wrap": True,
            "size": "sm",
            "color": COLORS['accent'],
            "margin": "lg"
        })

    # 答案按鈕：單選一點即答；多選為 toggle（已選標 ✅）
    buttons = []
    for char in letters:
        if is_multi:
            label = f"✅ {char}" if char in selected else char
            data = f"tog={char}&sel={selected}&id={idx}&l={lang}&t={cat}"
        else:
            label = char
            data = f"ans={char}&id={idx}&l={lang}&t={cat}"
        buttons.append({
            "type": "button",
            "style": "primary",
            "color": COLORS['primary'],
            "height": "sm",
            "action": {
                "type": "postback",
                "label": label,
                "data": data
            }
        })

    # 選項 ≤ 4 個 → 水平一排；5–6 個 → 垂直排列避免擠壓
    if len(buttons) <= 4:
        footer_contents = [{
            "type": "box",
            "layout": "horizontal",
            "spacing": "sm",
            "contents": buttons
        }]
    else:
        footer_contents = buttons

    if is_multi:
        footer_contents.append({
            "type": "button",
            "style": "primary",
            "color": COLORS['success'],
            "height": "sm",
            "action": {
                "type": "postback",
                "label": "✔️ 確認送出" if lang == 'cn' else "✔️ Submit",
                "data": f"sub=1&sel={selected}&id={idx}&l={lang}&t={cat}"
            }
        })

    lang_emoji = "🇹🇼" if lang == 'cn' else "🇺🇸"

    return {
        "type": "flex",
        "altText": f"AWS {cat} 練習",
        "contents": {
            "type": "bubble",
            "size": "mega",
            "header": {
                "type": "box",
                "layout": "vertical",
                "contents": [{
                    "type": "text",
                    "text": f"{lang_emoji} AWS {cat} 練習" + (f"｜{progress}" if progress else ""),
                    "size": "xs",
                    "color": COLORS['text_light']
                }]
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "md",
                "contents": body_contents
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": footer_contents
            }
        }
    }

def result_flex(is_correct, correct_ans, explain, lang, cat):
    """答題結果畫面"""
    if is_correct:
        result_text = "🎉 答對了！"
        result_color = COLORS['success']
    else:
        result_text = f"💭 答錯了"
        result_color = COLORS['error']
    
    return {
        "type": "flex",
        "altText": "答題結果",
        "contents": {
            "type": "bubble",
            "size": "kilo",
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "md",
                "contents": [
                    {
                        "type": "text",
                        "text": result_text,
                        "weight": "bold",
                        "size": "lg",
                        "color": result_color
                    },
                    {
                        "type": "text",
                        "text": f"{'正確答案' if lang == 'cn' else 'Correct Answer'}: {correct_ans}",
                        "size": "sm",
                        "color": COLORS['text_dark'],
                        "margin": "sm"
                    },
                    {
                        "type": "separator",
                        "margin": "md"
                    },
                    {
                        "type": "text",
                        "text": f"💡 {'解析' if lang == 'cn' else 'Explanation'}",
                        "size": "xs",
                        "color": COLORS['text_dark'],
                        "weight": "bold",
                        "margin": "md"
                    },
                    {
                        "type": "text",
                        "text": explain,
                        "size": "xs",
                        "color": COLORS['text_light'],
                        "wrap": True,
                        "margin": "sm"
                    }
                ]
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": COLORS['primary'],
                        "action": {
                            "type": "postback",
                            "label": "➡️ 下一題" if lang == 'cn' else "➡️ Next",
                            "data": f"action=start&lang={lang}&type={cat}"
                        },
                        "height": "sm"
                    },
                    {
                        "type": "button",
                        "style": "secondary",
                        "action": {
                            "type": "postback",
                            "label": "🏠 主選單" if lang == 'cn' else "🏠 Menu",
                            "data": "menu=main"
                        },
                        "height": "sm"
                    }
                ]
            }
        }
    }

# ==================== 路由處理 ====================

@app.route("/")
def home():
    """首頁"""
    return f"""
    <html>
    <head><title>AWS LINE Bot</title></head>
    <body style="font-family: Arial; padding: 20px; background: #f5f5f5;">
        <h1 style="color: {COLORS['primary']}">✅ AWS 證照練習助手</h1>
        <p>📚 SAA 題庫：{len(QUESTIONS['SAA'])} 題</p>
        <p>📚 SAP 題庫：{len(QUESTIONS['SAP'])} 題</p>
        <p>🔗 <a href="https://line.me/R/ti/p/@your-bot-id">加入 LINE 好友</a></p>
    </body>
    </html>
    """

@app.route("/callback", methods=['POST'])
def callback():
    """處理 LINE Webhook"""
    events = request.json.get('events', [])
    
    for event in events:
        tk = event.get('replyToken')
        user_id = event.get('source', {}).get('userId', 'default')

        # 加好友或傳送訊息 → 顯示主選單（關鍵字「重設」可清除全部進度）
        if event['type'] in ['message', 'follow']:
            msg_text = ''
            if event['type'] == 'message':
                msg_text = (event.get('message', {}).get('text', '') or '').strip().lower()
            if msg_text in ('reset', '重設', '重設進度', '重置', '重置進度'):
                clear_user_state(user_id)
                send_line(tk, [{
                    "type": "text",
                    "text": "🔄 你的作答進度已全部重設"
                }, welcome_flex()])
            else:
                send_line(tk, [welcome_flex()])
        
        # Postback 事件處理
        elif event['type'] == 'postback':
            data = parse_qs(event['postback']['data'], keep_blank_values=True)
            
            # 選擇語言
            if data.get('menu', [None])[0] == 'lang':
                send_line(tk, [lang_select_flex(data['type'][0])])

            # 選擇作答模式
            elif data.get('menu', [None])[0] == 'mode':
                send_line(tk, [mode_select_flex(data['type'][0], data['lang'][0])])

            # 重設該科該語言的進度
            elif data.get('menu', [None])[0] == 'reset':
                lang = data['lang'][0]
                cat = data['type'][0]
                get_user_state(user_id).pop((cat, lang), None)
                save_user_state(user_id)
                send_line(tk, [{
                    "type": "text",
                    "text": "🔄 進度已重設" if lang == 'cn' else "🔄 Progress reset"
                }, mode_select_flex(cat, lang)])

            # 開始出題（依使用者進度：順序接續／隨機不重複牌組）
            elif data.get('action', [None])[0] == 'start':
                lang = data['lang'][0]
                cat = data['type'][0]

                # 過濾出有對應語言完整內容的題目（題幹 + ≥4 選項 + 答案 ⊆ 選項）
                def _pool_ok(q):
                    if lang == 'cn':
                        return q['q_cn'] and len(q['opts_cn']) >= 4 and set(q['ans']) <= set(q['opts_cn'])
                    return q['q_en'] and len(q['opts_en']) >= 4 and set(q['ans']) <= set(q['opts_en'])

                pool = [i for i, q in enumerate(QUESTIONS[cat]) if _pool_ok(q)]
                
                if not pool:
                    send_line(tk, [{
                        "type": "text",
                        "text": f"❌ {cat} {'中文' if lang == 'cn' else '英文'}題庫目前沒有題目"
                    }])
                else:
                    key = (cat, lang)
                    ustate = get_user_state(user_id)
                    mode = data.get('mode', [None])[0]
                    sess = ustate.get(key)

                    # 點了模式按鈕（或尚無進度）→ 初始化該科進度
                    if mode in ('seq', 'rand') or sess is None:
                        sess = {'mode': mode if mode in ('seq', 'rand') else 'rand',
                                'ptr': 0, 'deck': []}
                        ustate[key] = sess

                    if sess['mode'] == 'seq':
                        if sess['ptr'] >= len(pool):
                            sess['ptr'] = 0  # 整組做完，從頭開始
                        pos = sess['ptr']
                        idx = pool[pos]
                        sess['ptr'] += 1
                        progress = (f"第 {pos + 1} / {len(pool)} 題" if lang == 'cn'
                                    else f"Question {pos + 1} / {len(pool)}")
                    else:
                        if not sess['deck']:
                            sess['deck'] = pool[:]
                            random.shuffle(sess['deck'])
                        idx = sess['deck'].pop()
                        progress = (f"隨機｜本組剩餘 {len(sess['deck'])} 題" if lang == 'cn'
                                    else f"Random｜{len(sess['deck'])} left in deck")

                    save_user_state(user_id)
                    send_line(tk, [question_flex(cat, lang, idx, progress=progress)])
            
            # 多選題：切換選取狀態後重送題目畫面
            elif 'tog' in data:
                char = data['tog'][0]
                sel = set(data.get('sel', [''])[0])
                sel ^= {char}
                new_sel = ''.join(sorted(sel))
                q_idx = int(data['id'][0])
                lang = data['l'][0]
                cat = data['t'][0]

                send_line(tk, [question_flex(cat, lang, q_idx, new_sel)])

            # 多選題：確認送出，以集合相等判分
            elif 'sub' in data:
                sel = data.get('sel', [''])[0]
                q_idx = int(data['id'][0])
                lang = data['l'][0]
                cat = data['t'][0]

                q = QUESTIONS[cat][q_idx]
                explain = q['exp_cn'] if lang == 'cn' else q['exp_en']
                is_correct = (set(sel) == set(q['ans']))
                correct_disp = '、'.join(q['ans'])

                send_line(tk, [result_flex(is_correct, correct_disp, explain, lang, cat)])

            # 單選題：答題判斷（答案回伺服器端查表，不再由 postback 攜帶）
            elif 'ans' in data:
                user_ans = data['ans'][0]
                q_idx = int(data['id'][0])
                lang = data['l'][0]
                cat = data['t'][0]

                q = QUESTIONS[cat][q_idx]
                explain = q['exp_cn'] if lang == 'cn' else q['exp_en']
                is_correct = (user_ans == q['ans'])
                correct_disp = '、'.join(q['ans'])

                send_line(tk, [result_flex(is_correct, correct_disp, explain, lang, cat)])
            
            # 返回主選單
            elif data.get('menu', [None])[0] == 'main':
                send_line(tk, [welcome_flex()])
    
    return 'OK'

if __name__ == "__main__":
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)

"""Locale-aware random identity generator driven by proxy exit IP / country.

Generates realistic local names (both ASCII Latin form for international forms and native
script where applicable), site-compatible random usernames, and calendar-exact birth dates
for a target age range (default 18–30 years old). Zero third-party dependencies.
"""

from __future__ import annotations

import datetime as _dt
import re
import secrets
import unicodedata
from typing import Any

DEFAULT_MIN_AGE = 18
DEFAULT_MAX_AGE = 30
MIN_ALLOWED_AGE = 18
MAX_ALLOWED_AGE = 80
MAX_COUNT = 10
MIN_USERNAME_LEN = 4
MAX_USERNAME_LEN = 32

# Each locale profile maps a region key to:
#   locale: BCP-47 locale string
#   country: human-readable English country name (fallback when GeoIP lacks one)
#   male / female: list of (ascii_given, native_given) tuples
#   surnames: list of (ascii_surname, native_surname) tuples
#   native_order: "family_first" (e.g. JP/KR/CN/TW/HK/VN) or "given_first"
#   native_sep: separator between parts in native_full_name ("" for CJK, " " otherwise)
_LOCALE_PROFILES: dict[str, dict[str, Any]] = {
    "US": {
        "locale": "en-US",
        "country": "United States",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Liam", "Liam"), ("Noah", "Noah"), ("Ethan", "Ethan"), ("Lucas", "Lucas"),
            ("Mason", "Mason"), ("Logan", "Logan"), ("Caleb", "Caleb"), ("Owen", "Owen"),
            ("Nathan", "Nathan"), ("Ryan", "Ryan"), ("Dylan", "Dylan"), ("Hunter", "Hunter"),
            ("Carter", "Carter"), ("Wyatt", "Wyatt"), ("Austin", "Austin"), ("Tyler", "Tyler"),
            ("Brandon", "Brandon"), ("Connor", "Connor"), ("Jordan", "Jordan"), ("Evan", "Evan"),
        ],
        "female": [
            ("Olivia", "Olivia"), ("Emma", "Emma"), ("Ava", "Ava"), ("Sophia", "Sophia"),
            ("Mia", "Mia"), ("Harper", "Harper"), ("Chloe", "Chloe"), ("Hannah", "Hannah"),
            ("Madison", "Madison"), ("Grace", "Grace"), ("Natalie", "Natalie"), ("Zoe", "Zoe"),
            ("Claire", "Claire"), ("Savannah", "Savannah"), ("Brooklyn", "Brooklyn"), ("Audrey", "Audrey"),
            ("Hailey", "Hailey"), ("Riley", "Riley"), ("Maya", "Maya"), ("Lauren", "Lauren"),
        ],
        "surnames": [
            ("Miller", "Miller"), ("Davis", "Davis"), ("Anderson", "Anderson"), ("Taylor", "Taylor"),
            ("Thomas", "Thomas"), ("Moore", "Moore"), ("Jackson", "Jackson"), ("Martin", "Martin"),
            ("Thompson", "Thompson"), ("White", "White"), ("Harris", "Harris"), ("Clark", "Clark"),
            ("Lewis", "Lewis"), ("Walker", "Walker"), ("Hall", "Hall"), ("Young", "Young"),
            ("Allen", "Allen"), ("Wright", "Wright"), ("Scott", "Scott"), ("Baker", "Baker"),
            ("Nelson", "Nelson"), ("Carter", "Carter"), ("Mitchell", "Mitchell"), ("Parker", "Parker"),
        ],
    },
    "GB": {
        "locale": "en-GB",
        "country": "United Kingdom",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Oliver", "Oliver"), ("George", "George"), ("Harry", "Harry"), ("Jack", "Jack"),
            ("Charlie", "Charlie"), ("Alfie", "Alfie"), ("Archie", "Archie"), ("Callum", "Callum"),
            ("Toby", "Toby"), ("Finley", "Finley"), ("Edward", "Edward"), ("Harrison", "Harrison"),
            ("Lewis", "Lewis"), ("Jamie", "Jamie"), ("Rory", "Rory"), ("Theo", "Theo"),
        ],
        "female": [
            ("Amelia", "Amelia"), ("Isla", "Isla"), ("Freya", "Freya"), ("Poppy", "Poppy"),
            ("Emily", "Emily"), ("Lily", "Lily"), ("Evie", "Evie"), ("Charlotte", "Charlotte"),
            ("Sophie", "Sophie"), ("Daisy", "Daisy"), ("Phoebe", "Phoebe"), ("Imogen", "Imogen"),
            ("Maisie", "Maisie"), ("Harriet", "Harriet"), ("Georgia", "Georgia"), ("Eleanor", "Eleanor"),
        ],
        "surnames": [
            ("Davies", "Davies"), ("Evans", "Evans"), ("Wilson", "Wilson"), ("Roberts", "Roberts"),
            ("Robinson", "Robinson"), ("Thompson", "Thompson"), ("Hughes", "Hughes"), ("Edwards", "Edwards"),
            ("Green", "Green"), ("Wood", "Wood"), ("Turner", "Turner"), ("Cooper", "Cooper"),
            ("Ward", "Ward"), ("Morris", "Morris"), ("Bennett", "Bennett"), ("Shaw", "Shaw"),
            ("Harrison", "Harrison"), ("Chapman", "Chapman"), ("Fletcher", "Fletcher"), ("Barker", "Barker"),
        ],
    },
    "CA": {
        "locale": "en-CA",
        "country": "Canada",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Liam", "Liam"), ("Noah", "Noah"), ("William", "William"), ("Benjamin", "Benjamin"),
            ("Lucas", "Lucas"), ("Nathan", "Nathan"), ("Owen", "Owen"), ("Samuel", "Samuel"),
            ("Gabriel", "Gabriel"), ("Caleb", "Caleb"), ("Tristan", "Tristan"), ("Nolan", "Nolan"),
            ("Benoit", "Benoit"), ("Julien", "Julien"), ("Kieran", "Kieran"), ("Reid", "Reid"),
        ],
        "female": [
            ("Emma", "Emma"), ("Olivia", "Olivia"), ("Charlotte", "Charlotte"), ("Chloe", "Chloe"),
            ("Hannah", "Hannah"), ("Claire", "Claire"), ("Camille", "Camille"), ("Maya", "Maya"),
            ("Avery", "Avery"), ("Mackenzie", "Mackenzie"), ("Paige", "Paige"), ("Sydney", "Sydney"),
            ("Noemie", "Noémie"), ("Leah", "Leah"), ("Rachel", "Rachel"), ("Autumn", "Autumn"),
        ],
        "surnames": [
            ("Tremblay", "Tremblay"), ("Gagnon", "Gagnon"), ("Roy", "Roy"), ("Bouchard", "Bouchard"),
            ("MacDonald", "MacDonald"), ("Campbell", "Campbell"), ("Fraser", "Fraser"), ("Stewart", "Stewart"),
            ("Reid", "Reid"), ("Ross", "Ross"), ("Leblanc", "Leblanc"), ("Cote", "Côté"),
            ("Mercier", "Mercier"), ("Grant", "Grant"), ("Morrison", "Morrison"), ("Sinclair", "Sinclair"),
        ],
    },
    "AU": {
        "locale": "en-AU",
        "country": "Australia",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Lachlan", "Lachlan"), ("Jack", "Jack"), ("Cooper", "Cooper"), ("Liam", "Liam"),
            ("Mitchell", "Mitchell"), ("Callum", "Callum"), ("Harrison", "Harrison"), ("Riley", "Riley"),
            ("Flynn", "Flynn"), ("Toby", "Toby"), ("Hayden", "Hayden"), ("Declan", "Declan"),
            ("Jaxon", "Jaxon"), ("Bailey", "Bailey"), ("Blake", "Blake"), ("Jordan", "Jordan"),
        ],
        "female": [
            ("Charlotte", "Charlotte"), ("Chloe", "Chloe"), ("Ruby", "Ruby"), ("Matilda", "Matilda"),
            ("Sienna", "Sienna"), ("Zoe", "Zoe"), ("Gemma", "Gemma"), ("Tahlia", "Tahlia"),
            ("Maddison", "Maddison"), ("Georgia", "Georgia"), ("Isabella", "Isabella"), ("Chelsea", "Chelsea"),
            ("Jasmine", "Jasmine"), ("Keira", "Keira"), ("Tessa", "Tessa"), ("Phoebe", "Phoebe"),
        ],
        "surnames": [
            ("Kelly", "Kelly"), ("Ryan", "Ryan"), ("Walsh", "Walsh"), ("Murphy", "Murphy"),
            ("Anderson", "Anderson"), ("Mitchell", "Mitchell"), ("Campbell", "Campbell"), ("Murray", "Murray"),
            ("Robertson", "Robertson"), ("Thomson", "Thomson"), ("Edwards", "Edwards"), ("Stewart", "Stewart"),
            ("Reid", "Reid"), ("McDonald", "McDonald"), ("Watson", "Watson"), ("Baxter", "Baxter"),
        ],
    },
    "JP": {
        "locale": "ja-JP",
        "country": "Japan",
        "native_order": "family_first",
        "native_sep": " ",
        "male": [
            ("Ren", "蓮"), ("Haruto", "陽翔"), ("Yuto", "悠斗"), ("Sota", "颯太"),
            ("Kenta", "健太"), ("Daiki", "大輝"), ("Shota", "翔太"), ("Takumi", "拓海"),
            ("Riku", "陸"), ("Kaito", "海斗"), ("Yuki", "裕貴"), ("Hayato", "隼人"),
            ("Kazuki", "一輝"), ("Naoki", "直樹"), ("Ryota", "涼太"), ("Sora", "空"),
            ("Tatsuya", "達也"), ("Shun", "駿"), ("Kohei", "航平"), ("Yuma", "悠真"),
        ],
        "female": [
            ("Yui", "結衣"), ("Hina", "陽菜"), ("Aoi", "葵"), ("Sakura", "さくら"),
            ("Rin", "凛"), ("Mio", "美緒"), ("Haruka", "遥"), ("Nanami", "七海"),
            ("Ayaka", "彩花"), ("Misaki", "美咲"), ("Kanon", "花音"), ("Rina", "里奈"),
            ("Miyu", "美優"), ("Yuna", "優奈"), ("Honoka", "ほのか"), ("Kana", "香奈"),
            ("Chihiro", "千尋"), ("Natsuki", "菜月"), ("Airi", "愛莉"), ("Mayu", "真由"),
        ],
        "surnames": [
            ("Sato", "佐藤"), ("Suzuki", "鈴木"), ("Takahashi", "高橋"), ("Tanaka", "田中"),
            ("Watanabe", "渡辺"), ("Ito", "伊藤"), ("Yamamoto", "山本"), ("Nakamura", "中村"),
            ("Kobayashi", "小林"), ("Kato", "加藤"), ("Yoshida", "吉田"), ("Yamada", "山田"),
            ("Sasaki", "佐々木"), ("Yamaguchi", "山口"), ("Matsumoto", "松本"), ("Inoue", "井上"),
            ("Kimura", "木村"), ("Hayashi", "林"), ("Shimizu", "清水"), ("Mori", "森"),
        ],
    },
    "KR": {
        "locale": "ko-KR",
        "country": "South Korea",
        "native_order": "family_first",
        "native_sep": "",
        "male": [
            ("Minjun", "민준"), ("Seojun", "서준"), ("Doyun", "도윤"), ("Jiho", "지호"),
            ("Junseo", "준서"), ("Hyunwoo", "현우"), ("Jiwon", "지원"), ("Taehyun", "태현"),
            ("Sungmin", "성민"), ("Donghyun", "동현"), ("Jaehyun", "재현"), ("Seunghyun", "승현"),
            ("Jimin", "지민"), ("Minseok", "민석"), ("Kyungho", "경호"), ("Yejun", "예준"),
        ],
        "female": [
            ("Seoyeon", "서연"), ("Jiyeon", "지연"), ("Minji", "민지"), ("Soojin", "수진"),
            ("Jieun", "지은"), ("Hyejin", "혜진"), ("Yuna", "유나"), ("Eunji", "은지"),
            ("Yerin", "예린"), ("Subin", "수빈"), ("Chaewon", "채원"), ("Dahyun", "다현"),
            ("Soyeon", "소연"), ("Harin", "하린"), ("Nayeon", "나연"), ("Jihye", "지혜"),
        ],
        "surnames": [
            ("Kim", "김"), ("Lee", "이"), ("Park", "박"), ("Choi", "최"),
            ("Jung", "정"), ("Kang", "강"), ("Cho", "조"), ("Yoon", "윤"),
            ("Jang", "장"), ("Lim", "임"), ("Han", "한"), ("Oh", "오"),
            ("Seo", "서"), ("Shin", "신"), ("Kwon", "권"), ("Hwang", "황"),
        ],
    },
    "CN": {
        "locale": "zh-CN",
        "country": "China",
        "native_order": "family_first",
        "native_sep": "",
        "male": [
            ("Zixuan", "子轩"), ("Haoyu", "浩宇"), ("Yuchen", "宇辰"), ("Bowen", "博文"),
            ("Minghao", "明浩"), ("Junjie", "俊杰"), ("Zeyu", "泽宇"), ("Jiahao", "嘉豪"),
            ("Tianyu", "天宇"), ("Chengyu", "程宇"), ("Wenbo", "文博"), ("Kairan", "凯然"),
            ("Yifan", "一帆"), ("Ruihan", "睿涵"), ("Zhiyuan", "致远"), ("Haoran", "浩然"),
        ],
        "female": [
            ("Zihan", "梓涵"), ("Yutong", "雨桐"), ("Xinyi", "欣怡"), ("Shihan", "诗涵"),
            ("Kexin", "可欣"), ("Mengqi", "梦琪"), ("Ruoxi", "若曦"), ("Yuxin", "语欣"),
            ("Siqi", "思琪"), ("Jiayi", "嘉怡"), ("Wenxin", "文欣"), ("Yining", "一宁"),
            ("Qingyan", "清妍"), ("Zhiyi", "知意"), ("Anqi", "安琪"), ("Linxi", "林溪"),
        ],
        "surnames": [
            ("Lin", "林"), ("Chen", "陈"), ("Zhang", "张"), ("Wang", "王"),
            ("Liu", "刘"), ("Yang", "杨"), ("Huang", "黄"), ("Zhao", "赵"),
            ("Zhou", "周"), ("Wu", "吴"), ("Xu", "徐"), ("Sun", "孙"),
            ("Ma", "马"), ("Zhu", "朱"), ("Hu", "胡"), ("Guo", "郭"),
            ("He", "何"), ("Gao", "高"), ("Luo", "罗"), ("Zheng", "郑"),
        ],
    },
    "TW": {
        "locale": "zh-TW",
        "country": "Taiwan",
        "native_order": "family_first",
        "native_sep": "",
        "male": [
            ("Yuheng", "宇軒"), ("Chewei", "哲瑋"), ("Guanlin", "冠霖"), ("Powei", "柏緯"),
            ("Yuchen", "宥辰"), ("Weiting", "威廷"), ("Chunyu", "俊宇"), ("Chiahao", "家豪"),
            ("Yujie", "宇傑"), ("Yanting", "彥廷"), ("Chenghan", "承翰"), ("Tzuhao", "子豪"),
            ("KuanYu", "冠宇"), ("Mingche", "明哲"), ("Haoen", "浩恩"), ("Peicheng", "培誠"),
        ],
        "female": [
            ("Yiting", "怡婷"), ("Yajun", "雅君"), ("Peishan", "佩珊"), ("Yuchen", "語晨"),
            ("Shihan", "詩涵"), ("Yujie", "郁潔"), ("Chialing", "佳玲"), ("Yuxuan", "宇宣"),
            ("Pinxuan", "品萱"), ("Yichen", "宜臻"), ("Xinyu", "欣妤"), ("Weiting", "瑋婷"),
            ("Yunru", "韻如"), ("Jiaxuan", "佳璇"), ("Mengting", "孟庭"), ("Anni", "安妮"),
        ],
        "surnames": [
            ("Chen", "陳"), ("Lin", "林"), ("Huang", "黃"), ("Chang", "張"),
            ("Lee", "李"), ("Wang", "王"), ("Wu", "吳"), ("Liu", "劉"),
            ("Tsai", "蔡"), ("Yang", "楊"), ("Hsu", "許"), ("Cheng", "鄭"),
            ("Hsieh", "謝"), ("Kuo", "郭"), ("Hung", "洪"), ("Chou", "周"),
        ],
    },
    "HK": {
        "locale": "zh-HK",
        "country": "Hong Kong",
        "native_order": "family_first",
        "native_sep": "",
        "male": [
            ("Kahei", "家熙"), ("Tszhin", "梓軒"), ("Chunyin", "俊賢"), ("Lokhin", "樂軒"),
            ("HoYin", "浩然"), ("Wingkit", "永傑"), ("Pakho", "柏豪"), ("Cheukyin", "卓賢"),
            ("Kaming", "家明"), ("Yatlong", "逸朗"), ("Waiyip", "偉業"), ("Chunhei", "俊熙"),
            ("Siuhei", "兆熙"), ("Manhin", "文軒"), ("Tszlong", "子朗"), ("Hokyin", "學賢"),
        ],
        "female": [
            ("Kayan", "嘉欣"), ("Wingyan", "詠欣"), ("Tszching", "芷晴"), ("Hoiying", "凱盈"),
            ("Puiyan", "佩欣"), ("Szelok", "思樂"), ("Yanting", "欣婷"), ("Cheukwing", "卓穎"),
            ("Manhei", "文熙"), ("Lokyee", "樂怡"), ("Hoiyan", "凱欣"), ("Winglam", "詠琳"),
            ("Sumyee", "心怡"), ("Kaman", "嘉敏"), ("Chingman", "靜雯"), ("Tszkiu", "梓翹"),
        ],
        "surnames": [
            ("Chan", "陳"), ("Wong", "黃"), ("Lee", "李"), ("Cheung", "張"),
            ("Lau", "劉"), ("Lam", "林"), ("Leung", "梁"), ("Ho", "何"),
            ("Ng", "吳"), ("Kwok", "郭"), ("Chow", "周"), ("Cheng", "鄭"),
            ("Tsui", "徐"), ("Yeung", "楊"), ("Tang", "鄧"), ("Fung", "馮"),
        ],
    },
    "SG": {
        "locale": "en-SG",
        "country": "Singapore",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Ethan", "Ethan"), ("Ryan", "Ryan"), ("Marcus", "Marcus"), ("Caleb", "Caleb"),
            ("Darren", "Darren"), ("Joshua", "Joshua"), ("Weiming", "Weiming"), ("Junjie", "Junjie"),
            ("Haziq", "Haziq"), ("Danish", "Danish"), ("Rohan", "Rohan"), ("Bryan", "Bryan"),
            ("Zhiwei", "Zhiwei"), ("Kelvin", "Kelvin"), ("Isaac", "Isaac"), ("Alvin", "Alvin"),
        ],
        "female": [
            ("Rachel", "Rachel"), ("Chloe", "Chloe"), ("Cheryl", "Cheryl"), ("Nicole", "Nicole"),
            ("Valerie", "Valerie"), ("Charmaine", "Charmaine"), ("Jiaxuan", "Jiaxuan"), ("Huiwen", "Huiwen"),
            ("Nurul", "Nurul"), ("Aisyah", "Aisyah"), ("Priya", "Priya"), ("Clarice", "Clarice"),
            ("Melissa", "Melissa"), ("Evelyn", "Evelyn"), ("Sheryl", "Sheryl"), ("Felicia", "Felicia"),
        ],
        "surnames": [
            ("Tan", "Tan"), ("Lim", "Lim"), ("Lee", "Lee"), ("Ng", "Ng"),
            ("Ong", "Ong"), ("Wong", "Wong"), ("Goh", "Goh"), ("Chua", "Chua"),
            ("Chan", "Chan"), ("Koh", "Koh"), ("Teo", "Teo"), ("Ang", "Ang"),
            ("Yeo", "Yeo"), ("Tay", "Tay"), ("Low", "Low"), ("Ho", "Ho"),
        ],
    },
    "DE": {
        "locale": "de-DE",
        "country": "Germany",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Lukas", "Lukas"), ("Leon", "Leon"), ("Jonas", "Jonas"), ("Felix", "Felix"),
            ("Maximilian", "Maximilian"), ("Niklas", "Niklas"), ("Tim", "Tim"), ("Jan", "Jan"),
            ("Moritz", "Moritz"), ("Fabian", "Fabian"), ("Philipp", "Philipp"), ("Tobias", "Tobias"),
            ("Julian", "Julian"), ("Florian", "Florian"), ("Bastian", "Bastian"), ("Hendrik", "Hendrik"),
        ],
        "female": [
            ("Hannah", "Hannah"), ("Lena", "Lena"), ("Lea", "Lea"), ("Laura", "Laura"),
            ("Anna", "Anna"), ("Lisa", "Lisa"), ("Sarah", "Sarah"), ("Julia", "Julia"),
            ("Marie", "Marie"), ("Katharina", "Katharina"), ("Sophie", "Sophie"), ("Johanna", "Johanna"),
            ("Lara", "Lara"), ("Alina", "Alina"), ("Clara", "Clara"), ("Miriam", "Miriam"),
        ],
        "surnames": [
            ("Mueller", "Müller"), ("Schmidt", "Schmidt"), ("Schneider", "Schneider"), ("Fischer", "Fischer"),
            ("Weber", "Weber"), ("Meyer", "Meyer"), ("Wagner", "Wagner"), ("Becker", "Becker"),
            ("Schulz", "Schulz"), ("Hoffmann", "Hoffmann"), ("Schaefer", "Schäfer"), ("Koch", "Koch"),
            ("Bauer", "Bauer"), ("Richter", "Richter"), ("Klein", "Klein"), ("Wolf", "Wolf"),
            ("Neumann", "Neumann"), ("Schwarz", "Schwarz"), ("Krueger", "Krüger"), ("Braun", "Braun"),
        ],
    },
    "FR": {
        "locale": "fr-FR",
        "country": "France",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Lucas", "Lucas"), ("Hugo", "Hugo"), ("Theo", "Théo"), ("Enzo", "Enzo"),
            ("Nathan", "Nathan"), ("Maxime", "Maxime"), ("Antoine", "Antoine"), ("Thomas", "Thomas"),
            ("Alexandre", "Alexandre"), ("Clement", "Clément"), ("Baptiste", "Baptiste"), ("Romain", "Romain"),
            ("Quentin", "Quentin"), ("Louis", "Louis"), ("Arthur", "Arthur"), ("Valentin", "Valentin"),
        ],
        "female": [
            ("Camille", "Camille"), ("Lea", "Léa"), ("Manon", "Manon"), ("Chloe", "Chloé"),
            ("Ines", "Inès"), ("Clara", "Clara"), ("Emma", "Emma"), ("Oceane", "Océane"),
            ("Pauline", "Pauline"), ("Juliette", "Juliette"), ("Lucie", "Lucie"), ("Mathilde", "Mathilde"),
            ("Marine", "Marine"), ("Margaux", "Margaux"), ("Clemence", "Clémence"), ("Jade", "Jade"),
        ],
        "surnames": [
            ("Martin", "Martin"), ("Bernard", "Bernard"), ("Thomas", "Thomas"), ("Petit", "Petit"),
            ("Robert", "Robert"), ("Richard", "Richard"), ("Durand", "Durand"), ("Dubois", "Dubois"),
            ("Moreau", "Moreau"), ("Laurent", "Laurent"), ("Simon", "Simon"), ("Michel", "Michel"),
            ("Lefebvre", "Lefebvre"), ("Leroy", "Leroy"), ("Roux", "Roux"), ("David", "David"),
            ("Bertrand", "Bertrand"), ("Morel", "Morel"), ("Fournier", "Fournier"), ("Girard", "Girard"),
        ],
    },
    "ES": {
        "locale": "es-ES",
        "country": "Spain",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Alejandro", "Alejandro"), ("Daniel", "Daniel"), ("Pablo", "Pablo"), ("Adrian", "Adrián"),
            ("Alvaro", "Álvaro"), ("David", "David"), ("Javier", "Javier"), ("Carlos", "Carlos"),
            ("Diego", "Diego"), ("Sergio", "Sergio"), ("Hugo", "Hugo"), ("Marcos", "Marcos"),
            ("Mateo", "Mateo"), ("Lucas", "Lucas"), ("Nicolas", "Nicolás"), ("Raul", "Raúl"),
        ],
        "female": [
            ("Lucia", "Lucía"), ("Paula", "Paula"), ("Maria", "María"), ("Sara", "Sara"),
            ("Alba", "Alba"), ("Marta", "Marta"), ("Claudia", "Claudia"), ("Laura", "Laura"),
            ("Elena", "Elena"), ("Carmen", "Carmen"), ("Sofia", "Sofía"), ("Irene", "Irene"),
            ("Valeria", "Valeria"), ("Noelia", "Noelia"), ("Andrea", "Andrea"), ("Raquel", "Raquel"),
        ],
        "surnames": [
            ("Garcia", "García"), ("Rodriguez", "Rodríguez"), ("Gonzalez", "González"), ("Fernandez", "Fernández"),
            ("Lopez", "López"), ("Martinez", "Martínez"), ("Sanchez", "Sánchez"), ("Perez", "Pérez"),
            ("Gomez", "Gómez"), ("Martin", "Martín"), ("Jimenez", "Jiménez"), ("Ruiz", "Ruiz"),
            ("Hernandez", "Hernández"), ("Diaz", "Díaz"), ("Moreno", "Moreno"), ("Alvarez", "Álvarez"),
        ],
    },
    "BR": {
        "locale": "pt-BR",
        "country": "Brazil",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Gabriel", "Gabriel"), ("Lucas", "Lucas"), ("Matheus", "Matheus"), ("Pedro", "Pedro"),
            ("Rafael", "Rafael"), ("Felipe", "Felipe"), ("Guilherme", "Guilherme"), ("Gustavo", "Gustavo"),
            ("Vinicius", "Vinícius"), ("Bruno", "Bruno"), ("Thiago", "Thiago"), ("Caio", "Caio"),
            ("Henrique", "Henrique"), ("Eduardo", "Eduardo"), ("Leonardo", "Leonardo"), ("Rodrigo", "Rodrigo"),
        ],
        "female": [
            ("Beatriz", "Beatriz"), ("Larissa", "Larissa"), ("Julia", "Júlia"), ("Camila", "Camila"),
            ("Mariana", "Mariana"), ("Amanda", "Amanda"), ("Leticia", "Letícia"), ("Gabriela", "Gabriela"),
            ("Fernanda", "Fernanda"), ("Carolina", "Carolina"), ("Isabela", "Isabela"), ("Bruna", "Bruna"),
            ("Luiza", "Luíza"), ("Bianca", "Bianca"), ("Vitoria", "Vitória"), ("Rafaela", "Rafaela"),
        ],
        "surnames": [
            ("Silva", "Silva"), ("Santos", "Santos"), ("Oliveira", "Oliveira"), ("Souza", "Souza"),
            ("Rodrigues", "Rodrigues"), ("Ferreira", "Ferreira"), ("Alves", "Alves"), ("Pereira", "Pereira"),
            ("Lima", "Lima"), ("Gomes", "Gomes"), ("Costa", "Costa"), ("Ribeiro", "Ribeiro"),
            ("Martins", "Martins"), ("Carvalho", "Carvalho"), ("Almeida", "Almeida"), ("Araujo", "Araújo"),
        ],
    },
    "IT": {
        "locale": "it-IT",
        "country": "Italy",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Lorenzo", "Lorenzo"), ("Matteo", "Matteo"), ("Alessandro", "Alessandro"), ("Andrea", "Andrea"),
            ("Francesco", "Francesco"), ("Davide", "Davide"), ("Federico", "Federico"), ("Riccardo", "Riccardo"),
            ("Luca", "Luca"), ("Marco", "Marco"), ("Simone", "Simone"), ("Gabriele", "Gabriele"),
            ("Tommaso", "Tommaso"), ("Filippo", "Filippo"), ("Giacomo", "Giacomo"), ("Nicolo", "Nicolò"),
        ],
        "female": [
            ("Giulia", "Giulia"), ("Chiara", "Chiara"), ("Sara", "Sara"), ("Martina", "Martina"),
            ("Francesca", "Francesca"), ("Federica", "Federica"), ("Alessia", "Alessia"), ("Elena", "Elena"),
            ("Sofia", "Sofia"), ("Giorgia", "Giorgia"), ("Alice", "Alice"), ("Beatrice", "Beatrice"),
            ("Valentina", "Valentina"), ("Camilla", "Camilla"), ("Arianna", "Arianna"), ("Greta", "Greta"),
        ],
        "surnames": [
            ("Rossi", "Rossi"), ("Russo", "Russo"), ("Ferrari", "Ferrari"), ("Esposito", "Esposito"),
            ("Bianchi", "Bianchi"), ("Romano", "Romano"), ("Colombo", "Colombo"), ("Ricci", "Ricci"),
            ("Marino", "Marino"), ("Greco", "Greco"), ("Bruno", "Bruno"), ("Gallo", "Gallo"),
            ("Conti", "Conti"), ("De Luca", "De Luca"), ("Mancini", "Mancini"), ("Costa", "Costa"),
        ],
    },
    "NL": {
        "locale": "nl-NL",
        "country": "Netherlands",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Daan", "Daan"), ("Sem", "Sem"), ("Lucas", "Lucas"), ("Milan", "Milan"),
            ("Bram", "Bram"), ("Luuk", "Luuk"), ("Thijs", "Thijs"), ("Jesse", "Jesse"),
            ("Stijn", "Stijn"), ("Lars", "Lars"), ("Ruben", "Ruben"), ("Timo", "Timo"),
            ("Sander", "Sander"), ("Joris", "Joris"), ("Koen", "Koen"), ("Niels", "Niels"),
        ],
        "female": [
            ("Sophie", "Sophie"), ("Emma", "Emma"), ("Julia", "Julia"), ("Sanne", "Sanne"),
            ("Lotte", "Lotte"), ("Anouk", "Anouk"), ("Eva", "Eva"), ("Fleur", "Fleur"),
            ("Noa", "Noa"), ("Iris", "Iris"), ("Mila", "Mila"), ("Tessa", "Tessa"),
            ("Roos", "Roos"), ("Amber", "Amber"), ("Isa", "Isa"), ("Femke", "Femke"),
        ],
        "surnames": [
            ("Bakker", "Bakker"), ("Jansen", "Jansen"), ("Visser", "Visser"), ("Smit", "Smit"),
            ("Meijer", "Meijer"), ("Mulder", "Mulder"), ("Bos", "Bos"), ("Vos", "Vos"),
            ("Peters", "Peters"), ("Hendriks", "Hendriks"), ("Dekker", "Dekker"), ("Brouwer", "Brouwer"),
            ("Dijkstra", "Dijkstra"), ("Vermeer", "Vermeer"), ("Koster", "Koster"), ("Kramer", "Kramer"),
        ],
    },
    "RU": {
        "locale": "ru-RU",
        "country": "Russia",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Alexander", "Александр"), ("Dmitry", "Дмитрий"), ("Maxim", "Максим"), ("Artem", "Артём"),
            ("Ivan", "Иван"), ("Nikita", "Никита"), ("Alexey", "Алексей"), ("Kirill", "Кирилл"),
            ("Sergey", "Сергей"), ("Andrey", "Андрей"), ("Egor", "Егор"), ("Roman", "Роман"),
            ("Ilya", "Илья"), ("Pavel", "Павел"), ("Vladislav", "Владислав"), ("Timur", "Тимур"),
        ],
        "female": [
            ("Anastasia", "Анастасия"), ("Daria", "Дарья"), ("Maria", "Мария"), ("Anna", "Анна"),
            ("Polina", "Полина"), ("Ekaterina", "Екатерина"), ("Alina", "Алина"), ("Ksenia", "Ксения"),
            ("Valeria", "Валерия"), ("Sofia", "София"), ("Viktoria", "Виктория"), ("Olga", "Ольга"),
            ("Natalia", "Наталья"), ("Veronika", "Вероника"), ("Yulia", "Юлия"), ("Elena", "Елена"),
        ],
        "surnames": [
            ("Ivanov", "Иванов"), ("Smirnov", "Смирнов"), ("Kuznetsov", "Кузнецов"), ("Popov", "Попов"),
            ("Sokolov", "Соколов"), ("Lebedev", "Лебедев"), ("Kozlov", "Козлов"), ("Novikov", "Новиков"),
            ("Morozov", "Морозов"), ("Petrov", "Петров"), ("Volkov", "Волков"), ("Solovyov", "Соловьёв"),
            ("Vasiliev", "Васильев"), ("Zaitsev", "Зайцев"), ("Pavlov", "Павлов"), ("Orlov", "Орлов"),
        ],
    },
    "IN": {
        "locale": "en-IN",
        "country": "India",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Aarav", "Aarav"), ("Rohan", "Rohan"), ("Arjun", "Arjun"), ("Aditya", "Aditya"),
            ("Vikram", "Vikram"), ("Siddharth", "Siddharth"), ("Karan", "Karan"), ("Nikhil", "Nikhil"),
            ("Rahul", "Rahul"), ("Varun", "Varun"), ("Aniket", "Aniket"), ("Pranav", "Pranav"),
            ("Dev", "Dev"), ("Harsh", "Harsh"), ("Kunal", "Kunal"), ("Yash", "Yash"),
        ],
        "female": [
            ("Ananya", "Ananya"), ("Priya", "Priya"), ("Aditi", "Aditi"), ("Shreya", "Shreya"),
            ("Neha", "Neha"), ("Kavya", "Kavya"), ("Meera", "Meera"), ("Divya", "Divya"),
            ("Ishita", "Ishita"), ("Riya", "Riya"), ("Aisha", "Aisha"), ("Sneha", "Sneha"),
            ("Tanvi", "Tanvi"), ("Pooja", "Pooja"), ("Nandini", "Nandini"), ("Simran", "Simran"),
        ],
        "surnames": [
            ("Sharma", "Sharma"), ("Verma", "Verma"), ("Patel", "Patel"), ("Gupta", "Gupta"),
            ("Singh", "Singh"), ("Kumar", "Kumar"), ("Mehta", "Mehta"), ("Joshi", "Joshi"),
            ("Nair", "Nair"), ("Reddy", "Reddy"), ("Iyer", "Iyer"), ("Kapoor", "Kapoor"),
            ("Malhotra", "Malhotra"), ("Bhat", "Bhat"), ("Desai", "Desai"), ("Kulkarni", "Kulkarni"),
        ],
    },
    "SE": {
        "locale": "sv-SE",
        "country": "Sweden",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Oscar", "Oscar"), ("Lucas", "Lucas"), ("Viktor", "Viktor"), ("Filip", "Filip"),
            ("Emil", "Emil"), ("Elias", "Elias"), ("Gustav", "Gustav"), ("Anton", "Anton"),
            ("Erik", "Erik"), ("Albin", "Albin"), ("Axel", "Axel"), ("Linus", "Linus"),
            ("Isak", "Isak"), ("Hugo", "Hugo"), ("Ludvig", "Ludvig"), ("Nils", "Nils"),
        ],
        "female": [
            ("Emma", "Emma"), ("Maja", "Maja"), ("Elin", "Elin"), ("Julia", "Julia"),
            ("Hanna", "Hanna"), ("Wilma", "Wilma"), ("Ebba", "Ebba"), ("Linnea", "Linnéa"),
            ("Alva", "Alva"), ("Astrid", "Astrid"), ("Klara", "Klara"), ("Freja", "Freja"),
            ("Agnes", "Agnes"), ("Moa", "Moa"), ("Sofia", "Sofia"), ("Saga", "Saga"),
        ],
        "surnames": [
            ("Andersson", "Andersson"), ("Johansson", "Johansson"), ("Karlsson", "Karlsson"), ("Nilsson", "Nilsson"),
            ("Eriksson", "Eriksson"), ("Larsson", "Larsson"), ("Olsson", "Olsson"), ("Persson", "Persson"),
            ("Svensson", "Svensson"), ("Gustafsson", "Gustafsson"), ("Lindberg", "Lindberg"), ("Lindqvist", "Lindqvist"),
            ("Bergstrom", "Bergström"), ("Holm", "Holm"), ("Nystrom", "Nyström"), ("Sandberg", "Sandberg"),
        ],
    },
    "PL": {
        "locale": "pl-PL",
        "country": "Poland",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Jakub", "Jakub"), ("Kacper", "Kacper"), ("Mateusz", "Mateusz"), ("Szymon", "Szymon"),
            ("Michal", "Michał"), ("Bartosz", "Bartosz"), ("Filip", "Filip"), ("Dawid", "Dawid"),
            ("Piotr", "Piotr"), ("Maciej", "Maciej"), ("Kamil", "Kamil"), ("Oskar", "Oskar"),
            ("Wiktor", "Wiktor"), ("Jan", "Jan"), ("Tomasz", "Tomasz"), ("Pawel", "Paweł"),
        ],
        "female": [
            ("Julia", "Julia"), ("Zuzanna", "Zuzanna"), ("Wiktoria", "Wiktoria"), ("Maja", "Maja"),
            ("Natalia", "Natalia"), ("Aleksandra", "Aleksandra"), ("Karolina", "Karolina"), ("Zofia", "Zofia"),
            ("Oliwia", "Oliwia"), ("Martyna", "Martyna"), ("Weronika", "Weronika"), ("Alicja", "Alicja"),
            ("Amelia", "Amelia"), ("Klaudia", "Klaudia"), ("Emilia", "Emilia"), ("Kinga", "Kinga"),
        ],
        "surnames": [
            ("Nowak", "Nowak"), ("Kowalski", "Kowalski"), ("Wisniewski", "Wiśniewski"), ("Wojcik", "Wójcik"),
            ("Kowalczyk", "Kowalczyk"), ("Kaminski", "Kamiński"), ("Lewandowski", "Lewandowski"), ("Zielinski", "Zieliński"),
            ("Szymanski", "Szymański"), ("Wozniak", "Woźniak"), ("Dabrowski", "Dąbrowski"), ("Kozlowski", "Kozłowski"),
            ("Jankowski", "Jankowski"), ("Mazur", "Mazur"), ("Krawczyk", "Krawczyk"), ("Kaczmarek", "Kaczmarek"),
        ],
    },
    "VN": {
        "locale": "vi-VN",
        "country": "Vietnam",
        "native_order": "family_first",
        "native_sep": " ",
        "male": [
            ("Minh", "Minh"), ("Duc", "Đức"), ("Hoang", "Hoàng"), ("Huy", "Huy"),
            ("Tuan", "Tuấn"), ("Quang", "Quang"), ("Khang", "Khang"), ("Nam", "Nam"),
            ("Khanh", "Khánh"), ("Dung", "Dũng"), ("Phong", "Phong"), ("Kiet", "Kiệt"),
        ],
        "female": [
            ("Linh", "Linh"), ("Anh", "Anh"), ("Trang", "Trang"), ("Phuong", "Phương"),
            ("Thao", "Thảo"), ("Ngoc", "Ngọc"), ("Vy", "Vy"), ("Nhi", "Nhi"),
            ("My", "My"), ("Huong", "Hương"), ("Chi", "Chi"), ("Han", "Hân"),
        ],
        "surnames": [
            ("Nguyen", "Nguyễn"), ("Tran", "Trần"), ("Le", "Lê"), ("Pham", "Phạm"),
            ("Hoang", "Hoàng"), ("Huynh", "Huỳnh"), ("Phan", "Phan"), ("Vu", "Vũ"),
            ("Vo", "Võ"), ("Dang", "Đặng"), ("Bui", "Bùi"), ("Do", "Đỗ"),
        ],
    },
    "TH": {
        "locale": "th-TH",
        "country": "Thailand",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Nattapong", "ณัฐพงศ์"), ("Thanawat", "ธนวัฒน์"), ("Kittipong", "กิตติพงศ์"), ("Pawat", "ภวัต"),
            ("Sarawut", "สราวุธ"), ("Pongsakorn", "พงศกร"), ("Chaiwat", "ชัยวัฒน์"), ("Tanakorn", "ธนกร"),
            ("Worrachai", "วรชัย"), ("Arthit", "อาทิตย์"), ("Jirayu", "จิรายุ"), ("Nontawat", "นนทวัฒน์"),
        ],
        "female": [
            ("Nattaya", "ณัฐยา"), ("Ploy", "พลอย"), ("Kanya", "กัญญา"), ("Pimchanok", "พิมพ์ชนก"),
            ("Siriporn", "ศิริพร"), ("Chutima", "ชุติมา"), ("Nichapa", "ณิชาภา"), ("Waranya", "วรัญญา"),
            ("Panida", "พนิดา"), ("Supansa", "สุพรรษา"), ("Tanyarat", "ธัญรัตน์"), ("Kwanjai", "ขวัญใจ"),
        ],
        "surnames": [
            ("Srisai", "ศรีใส"), ("Charoen", "เจริญ"), ("Suksawat", "สุขสวัสดิ์"), ("Wongsawat", "วงศ์สวัสดิ์"),
            ("Boonmee", "บุญมี"), ("Chaiyaporn", "ชัยพร"), ("Rattanakul", "รัตนกุล"), ("Kittisak", "กิตติศักดิ์"),
            ("Somboon", "สมบูรณ์"), ("Thongchai", "ทองชัย"), ("Prasert", "ประเสริฐ"), ("Suwannapong", "สุวรรณพงศ์"),
        ],
    },
    "ID": {
        "locale": "id-ID",
        "country": "Indonesia",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Rizky", "Rizky"), ("Dimas", "Dimas"), ("Fajar", "Fajar"), ("Bagas", "Bagas"),
            ("Aditya", "Aditya"), ("Arif", "Arif"), ("Reza", "Reza"), ("Ilham", "Ilham"),
            ("Bayu", "Bayu"), ("Yoga", "Yoga"), ("Bima", "Bima"), ("Hendra", "Hendra"),
        ],
        "female": [
            ("Putri", "Putri"), ("Ayu", "Ayu"), ("Dewi", "Dewi"), ("Nadia", "Nadia"),
            ("Siti", "Siti"), ("Rina", "Rina"), ("Aulia", "Aulia"), ("Intan", "Intan"),
            ("Tiara", "Tiara"), ("Nabila", "Nabila"), ("Citra", "Citra"), ("Laras", "Laras"),
        ],
        "surnames": [
            ("Pratama", "Pratama"), ("Saputra", "Saputra"), ("Wijaya", "Wijaya"), ("Santoso", "Santoso"),
            ("Hidayat", "Hidayat"), ("Kusuma", "Kusuma"), ("Nugroho", "Nugroho"), ("Setiawan", "Setiawan"),
            ("Permana", "Permana"), ("Utomo", "Utomo"), ("Mahendra", "Mahendra"), ("Ramadhan", "Ramadhan"),
        ],
    },
    "TR": {
        "locale": "tr-TR",
        "country": "Turkey",
        "native_order": "given_first",
        "native_sep": " ",
        "male": [
            ("Emre", "Emre"), ("Burak", "Burak"), ("Mert", "Mert"), ("Kerem", "Kerem"),
            ("Yusuf", "Yusuf"), ("Can", "Can"), ("Kaan", "Kaan"), ("Arda", "Arda"),
            ("Omer", "Ömer"), ("Berk", "Berk"), ("Furkan", "Furkan"), ("Eren", "Eren"),
        ],
        "female": [
            ("Zeynep", "Zeynep"), ("Elif", "Elif"), ("Merve", "Merve"), ("Buse", "Buse"),
            ("Sude", "Sude"), ("Ece", "Ece"), ("Selin", "Selin"), ("Dilara", "Dilara"),
            ("Irem", "İrem"), ("Ceren", "Ceren"), ("Melis", "Melis"), ("Yagmur", "Yağmur"),
        ],
        "surnames": [
            ("Yilmaz", "Yılmaz"), ("Kaya", "Kaya"), ("Demir", "Demir"), ("Sahin", "Şahin"),
            ("Celik", "Çelik"), ("Yildiz", "Yıldız"), ("Aydin", "Aydın"), ("Ozdemir", "Özdemir"),
            ("Arslan", "Arslan"), ("Dogan", "Doğan"), ("Kilic", "Kılıç"), ("Aslan", "Aslan"),
        ],
    },
}

# Country-code aliases mapping neighboring / same-language regions to the closest curated name pool.
_COUNTRY_TO_POOL: dict[str, str] = {
    "AT": "DE",
    "CH": "DE",
    "LI": "DE",
    "BE": "FR",
    "LU": "FR",
    "MC": "FR",
    "MX": "ES",
    "AR": "ES",
    "CO": "ES",
    "CL": "ES",
    "PE": "ES",
    "PT": "BR",
    "NZ": "AU",
    "IE": "GB",
    "MO": "HK",
    "MY": "SG",
    "NO": "SE",
    "DK": "SE",
    "FI": "SE",
    "UA": "RU",
    "BY": "RU",
    "KZ": "RU",
    "PH": "US",
}


class IdentityGenerationError(ValueError):
    """Raised when identity generation constraints cannot be satisfied."""


def _ascii_slug(raw: str) -> str:
    """Fold text into clean lowercase ASCII letters only for username stems."""
    norm = unicodedata.normalize("NFKD", str(raw or ""))
    stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r"[^a-zA-Z]+", "", stripped).lower()


def _ascii_title(raw: str, *, fallback: str = "Alex") -> str:
    """Ensure ASCII Latin display text has clean spacing and capitalization."""
    norm = unicodedata.normalize("NFKD", str(raw or ""))
    stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^A-Za-z \-']", "", stripped).strip()
    if not cleaned:
        return fallback
    return " ".join(part[:1].upper() + part[1:] for part in cleaned.split())


def _subtract_years(day: _dt.date, years: int) -> _dt.date:
    """Subtract calendar years safely across leap day (Feb 29 -> Feb 28 in non-leap years)."""
    target_year = day.year - years
    try:
        return day.replace(year=target_year)
    except ValueError:
        return _dt.date(target_year, 2, 28)


def compute_age(birth_date: _dt.date, reference_date: _dt.date) -> int:
    """Compute exact completed age in years on `reference_date`."""
    had_birthday = (reference_date.month, reference_date.day) >= (birth_date.month, birth_date.day)
    return reference_date.year - birth_date.year - (0 if had_birthday else 1)


def generate_birth_date(
    *,
    min_age: int = DEFAULT_MIN_AGE,
    max_age: int = DEFAULT_MAX_AGE,
    reference_date: _dt.date | None = None,
) -> tuple[_dt.date, int]:
    """Generate a uniform random calendar date whose completed age is strictly in [min_age, max_age]."""
    if isinstance(min_age, bool) or isinstance(max_age, bool):
        raise IdentityGenerationError("min_age 与 max_age 必须为整数")
    try:
        lo = int(min_age)
        hi = int(max_age)
    except (TypeError, ValueError) as exc:
        raise IdentityGenerationError("min_age 与 max_age 必须为整数") from exc
    if lo < MIN_ALLOWED_AGE or hi > MAX_ALLOWED_AGE or lo > hi:
        raise IdentityGenerationError(
            f"年龄范围无效：需满足 {MIN_ALLOWED_AGE} <= min_age <= max_age <= {MAX_ALLOWED_AGE}"
        )
    today = reference_date or _dt.date.today()
    latest = _subtract_years(today, lo)
    earliest = _subtract_years(today, hi + 1) + _dt.timedelta(days=1)
    # Apply a 1-day buffer on both ends so age stays strictly in [lo, hi] across all timezones (UTC-12..UTC+14).
    if (latest - earliest).days >= 4:
        earliest += _dt.timedelta(days=1)
        latest -= _dt.timedelta(days=1)
    span_days = (latest - earliest).days
    if span_days < 0:
        raise IdentityGenerationError("无法在指定年龄范围内生成有效日期")
    dob = earliest + _dt.timedelta(days=secrets.randbelow(span_days + 1))
    age = compute_age(dob, today)
    return dob, age


def _build_username(
    first_ascii: str,
    last_ascii: str,
    birth_year: int,
    *,
    min_len: int,
    max_len: int,
    style: str,
    allow_underscore: bool,
    allow_dot: bool,
) -> str:
    f_slug = _ascii_slug(first_ascii) or "alex"
    l_slug = _ascii_slug(last_ascii) or "chen"

    seps: list[str] = [""]
    if style == "underscore":
        seps = ["_"]
    elif style == "dot":
        seps = ["."]
    elif style == "alnum":
        seps = [""]
    else:
        if allow_underscore:
            seps.append("_")
        if allow_dot:
            seps.append(".")

    sep = secrets.choice(seps)
    yr2 = f"{birth_year % 100:02d}"
    rand2 = f"{secrets.randbelow(90) + 10}"
    rand3 = f"{secrets.randbelow(900) + 100}"
    suffix = secrets.choice([yr2, rand2, rand3, str(birth_year), f"{yr2}{secrets.randbelow(10)}"])

    patterns = [
        f"{f_slug}{sep}{l_slug}{suffix}",
        f"{f_slug[:1]}{sep}{l_slug}{suffix}",
        f"{l_slug}{sep}{f_slug}{yr2}",
        f"{f_slug}{suffix}{sep}{l_slug[:3]}",
        f"{f_slug[:4]}{sep}{l_slug[:4]}{rand3}",
    ]
    if style in ("auto", "alnum"):
        patterns.append(f"{f_slug}{l_slug[:2]}{rand3}")
    cand = secrets.choice(patterns)

    # Enforce allowed separator policy and strip consecutive/edge separators.
    allowed_sep_chars = "".join(ch for ch in (set(seps) - {""}))
    if allowed_sep_chars:
        cand = re.sub(rf"[^a-z0-9{re.escape(allowed_sep_chars)}]", "", cand.lower())
        cand = re.sub(rf"[{re.escape(allowed_sep_chars)}]{{2,}}", sep or "", cand)
        cand = cand.strip("._")
    else:
        cand = re.sub(r"[^a-z0-9]", "", cand.lower())

    if not cand or not cand[0].isalpha():
        cand = f"{f_slug[:1] or 'a'}{cand}"

    if len(cand) > max_len:
        # Preserve trailing digits for entropy when truncating long name stems.
        tail = rand2 if max_len >= 6 else str(secrets.randbelow(10))
        stem_budget = max(1, max_len - len(tail))
        stem = cand[:stem_budget].rstrip("._")
        if not stem or not stem[0].isalpha():
            stem = (f_slug[:stem_budget] or "u")[:stem_budget]
        cand = f"{stem}{tail}"[:max_len]

    while len(cand) < min_len:
        cand += str(secrets.randbelow(10))

    cand = cand.rstrip("._")
    while len(cand) < min_len:
        cand += str(secrets.randbelow(10))
    return cand[:max_len]


# Curated per-country realistic address profiles covering all 47 primary & aliased countries.
# City tuple: (city_ascii, city_native, state_ascii, state_native, state_code, postal_pattern, district_pair)
# postal_pattern: '#' -> random digit 0-9, '@' -> random safe uppercase letter (excludes D,F,I,O,Q,U,W,Z for CA/GB/NL).
_POSTAL_LETTERS = "ABCEGHJKLMNPRSTVXY"

_ADDRESS_PROFILES: dict[str, dict[str, Any]] = {
    "US": {
        "country": "United States",
        "style": "us",
        "streets": [
            "Oakwood Ave", "Maple St", "Cedar Lane", "Pinecrest Dr", "Elmwood Blvd",
            "Riverview Rd", "Highland Ave", "Sunset Blvd", "Parkside Dr", "Meadowbrook Ln",
            "Willow Creek Rd", "Sycamore St", "Brookside Ave", "Lakeview Ter", "Ridgewood Dr",
        ],
        "cities": [
            ("Los Angeles", "Los Angeles", "California", "California", "CA", "900##", ("", "")),
            ("San Jose", "San Jose", "California", "California", "CA", "951##", ("", "")),
            ("San Francisco", "San Francisco", "California", "California", "CA", "941##", ("", "")),
            ("New York", "New York", "New York", "New York", "NY", "100##", ("", "")),
            ("Seattle", "Seattle", "Washington", "Washington", "WA", "981##", ("", "")),
            ("Austin", "Austin", "Texas", "Texas", "TX", "787##", ("", "")),
            ("Dallas", "Dallas", "Texas", "Texas", "TX", "752##", ("", "")),
            ("Chicago", "Chicago", "Illinois", "Illinois", "IL", "606##", ("", "")),
            ("Miami", "Miami", "Florida", "Florida", "FL", "331##", ("", "")),
            ("Ashburn", "Ashburn", "Virginia", "Virginia", "VA", "2014#", ("", "")),
            ("Boston", "Boston", "Massachusetts", "Massachusetts", "MA", "021##", ("", "")),
            ("Denver", "Denver", "Colorado", "Colorado", "CO", "802##", ("", "")),
            ("Atlanta", "Atlanta", "Georgia", "Georgia", "GA", "303##", ("", "")),
            ("Phoenix", "Phoenix", "Arizona", "Arizona", "AZ", "850##", ("", "")),
        ],
    },
    "GB": {
        "country": "United Kingdom",
        "style": "uk",
        "streets": [
            "High Street", "Station Road", "Victoria Road", "Church Lane", "Park Road",
            "King Street", "Queen's Road", "Mill Lane", "Green Lane", "Westbourne Grove",
        ],
        "cities": [
            ("London", "London", "England", "England", "ENG", "SW1# #@@", ("", "")),
            ("Manchester", "Manchester", "England", "England", "ENG", "M1 #@@", ("", "")),
            ("Birmingham", "Birmingham", "England", "England", "ENG", "B1 #@@", ("", "")),
            ("Bristol", "Bristol", "England", "England", "ENG", "BS1 #@@", ("", "")),
            ("Edinburgh", "Edinburgh", "Scotland", "Scotland", "SCT", "EH1 #@@", ("", "")),
            ("Leeds", "Leeds", "England", "England", "ENG", "LS1 #@@", ("", "")),
        ],
    },
    "CA": {
        "country": "Canada",
        "style": "us",
        "streets": [
            "King Street West", "Yonge Street", "Robson Street", "Queen Street",
            "Wellington Ave", "Linden Road", "Bayview Ave", "Spruce Street", "Maple Grove Rd",
        ],
        "cities": [
            ("Toronto", "Toronto", "Ontario", "Ontario", "ON", "M5@ #@#", ("", "")),
            ("Vancouver", "Vancouver", "British Columbia", "British Columbia", "BC", "V6@ #@#", ("", "")),
            ("Montreal", "Montréal", "Quebec", "Québec", "QC", "H2@ #@#", ("", "")),
            ("Ottawa", "Ottawa", "Ontario", "Ontario", "ON", "K1@ #@#", ("", "")),
            ("Calgary", "Calgary", "Alberta", "Alberta", "AB", "T2@ #@#", ("", "")),
        ],
    },
    "AU": {
        "country": "Australia",
        "style": "us",
        "streets": [
            "George Street", "Collins Street", "King Street", "Elizabeth Street",
            "Bourke Street", "Victoria Parade", "Flinders Lane", "Pacific Highway", "Clarence St",
        ],
        "cities": [
            ("Sydney", "Sydney", "New South Wales", "New South Wales", "NSW", "20##", ("", "")),
            ("Melbourne", "Melbourne", "Victoria", "Victoria", "VIC", "30##", ("", "")),
            ("Brisbane", "Brisbane", "Queensland", "Queensland", "QLD", "40##", ("", "")),
            ("Perth", "Perth", "Western Australia", "Western Australia", "WA", "60##", ("", "")),
            ("Adelaide", "Adelaide", "South Australia", "South Australia", "SA", "50##", ("", "")),
        ],
    },
    "JP": {
        "country": "Japan",
        "native_country": "日本",
        "style": "jp",
        "streets": [
            ("Chuo", "中央"), ("Honcho", "本町"), ("Sakuracho", "桜町"), ("Midori", "緑"),
            ("Asahi", "朝日"), ("Shinmachi", "新町"), ("Aoba", "青葉"), ("Matsubara", "松原"),
        ],
        "cities": [
            ("Tokyo", "東京", "Tokyo", "東京都", "13", "150-00##", ("Shibuya-ku", "渋谷区")),
            ("Tokyo", "東京", "Tokyo", "東京都", "13", "160-00##", ("Shinjuku-ku", "新宿区")),
            ("Tokyo", "東京", "Tokyo", "東京都", "13", "106-00##", ("Minato-ku", "港区")),
            ("Osaka", "大阪", "Osaka", "大阪府", "27", "530-00##", ("Kita-ku", "北区")),
            ("Yokohama", "横浜", "Kanagawa", "神奈川県", "14", "220-00##", ("Nishi-ku", "西区")),
            ("Nagoya", "名古屋", "Aichi", "愛知県", "23", "460-00##", ("Naka-ku", "中区")),
            ("Fukuoka", "福岡", "Fukuoka", "福岡県", "40", "810-00##", ("Chuo-ku", "中央区")),
        ],
    },
    "KR": {
        "country": "South Korea",
        "native_country": "대한민국",
        "style": "kr",
        "streets": [
            ("Jungang-daero", "중앙대로"), ("Sejong-ro", "세종로"), ("Hwarang-ro", "화랑로"),
            ("Nambu-ro", "남부로"), ("Dongbu-ro", "동부로"), ("Pyeonghwa-ro", "평화로"),
            ("Mirea-ro", "미래로"), ("Hanbit-ro", "한빛로"),
        ],
        "cities": [
            ("Seoul", "서울특별시", "Seoul", "서울특별시", "11", "06###", ("Gangnam-gu", "강남구")),
            ("Seoul", "서울특별시", "Seoul", "서울특별시", "11", "04###", ("Mapo-gu", "마포구")),
            ("Busan", "부산광역시", "Busan", "부산광역시", "26", "48###", ("Haeundae-gu", "해운대구")),
            ("Incheon", "인천광역시", "Incheon", "인천광역시", "28", "21###", ("Yeonsu-gu", "연수구")),
            ("Daegu", "대구광역시", "Daegu", "대구광역시", "27", "42###", ("Suseong-gu", "수성구")),
        ],
    },
    "CN": {
        "country": "China",
        "native_country": "中国",
        "style": "cn",
        "streets": [
            ("Zhongshan Road", "中山路"), ("Renmin Road", "人民路"), ("Jiefang Road", "解放路"),
            ("Jianshe Road", "建设路"), ("Xinhua Road", "新华路"), ("Heping Road", "和平路"),
            ("Guangming Road", "光明路"), ("Fuxing Road", "复兴路"),
        ],
        "cities": [
            ("Beijing", "北京市", "Beijing", "北京市", "BJ", "1000##", ("Chaoyang District", "朝阳区")),
            ("Shanghai", "上海市", "Shanghai", "上海市", "SH", "2000##", ("Jing'an District", "静安区")),
            ("Shenzhen", "深圳市", "Guangdong", "广东省", "GD", "5180##", ("Nanshan District", "南山区")),
            ("Guangzhou", "广州市", "Guangdong", "广东省", "GD", "5106##", ("Tianhe District", "天河区")),
            ("Hangzhou", "杭州市", "Zhejiang", "浙江省", "ZJ", "3100##", ("Xihu District", "西湖区")),
            ("Chengdu", "成都市", "Sichuan", "四川省", "SC", "6100##", ("Gaoxin District", "高新区")),
        ],
    },
    "TW": {
        "country": "Taiwan",
        "native_country": "台灣",
        "style": "tw",
        "streets": [
            ("Zhongshan Rd.", "中山路"), ("Zhongzheng Rd.", "中正路"), ("Minquan Rd.", "民權路"),
            ("Minsheng Rd.", "民生路"), ("Guangfu Rd.", "光復路"), ("Zhongxiao Rd.", "忠孝路"),
        ],
        "cities": [
            ("Taipei", "台北市", "Taipei", "台北市", "TPE", "106##", ("Da'an District", "大安區")),
            ("Taipei", "台北市", "Taipei", "台北市", "TPE", "110##", ("Xinyi District", "信義區")),
            ("New Taipei", "新北市", "New Taipei", "新北市", "NWT", "220##", ("Banqiao District", "板橋區")),
            ("Taichung", "台中市", "Taichung", "台中市", "TXG", "407##", ("Xitun District", "西屯區")),
            ("Kaohsiung", "高雄市", "Kaohsiung", "高雄市", "KHH", "806##", ("Qianzhen District", "前鎮區")),
        ],
    },
    "HK": {
        "country": "Hong Kong",
        "native_country": "香港",
        "style": "hk",
        "streets": [
            ("Hennessy Road", "軒尼詩道"), ("Queen's Road Central", "皇后大道中"),
            ("King's Road", "英皇道"), ("Lockhart Road", "駱克道"),
        ],
        "streets_by_state": {
            "HK": [
                ("Hennessy Road", "軒尼詩道"), ("Queen's Road Central", "皇后大道中"),
                ("King's Road", "英皇道"), ("Lockhart Road", "駱克道"),
            ],
            "KLN": [
                ("Nathan Road", "彌敦道"), ("Argyle Street", "亞皆老街"),
                ("Canton Road", "廣東道"), ("Prince Edward Road West", "太子道西"),
            ],
        },
        "cities": [
            ("Hong Kong", "香港", "Hong Kong Island", "香港島", "HK", "999077", ("Wan Chai", "灣仔")),
            ("Hong Kong", "香港", "Hong Kong Island", "香港島", "HK", "999077", ("Central", "中環")),
            ("Kowloon", "九龍", "Kowloon", "九龍", "KLN", "999077", ("Tsim Sha Tsui", "尖沙咀")),
            ("Kowloon", "九龍", "Kowloon", "九龍", "KLN", "999077", ("Mong Kok", "旺角")),
        ],
    },
    "SG": {
        "country": "Singapore",
        "style": "sg",
        "streets": [
            "Orchard Road", "Tampines Ave 4", "Jurong West St 61", "Bedok North Ave 3",
            "Ang Mo Kio Ave 8", "Bishan Street 22", "Clementi Ave 3", "Serangoon Central",
        ],
        "cities": [
            ("Singapore", "Singapore", "Singapore", "Singapore", "SG", "2388##", ("", "")),
            ("Singapore", "Singapore", "Singapore", "Singapore", "SG", "5201##", ("", "")),
            ("Singapore", "Singapore", "Singapore", "Singapore", "SG", "6406##", ("", "")),
            ("Singapore", "Singapore", "Singapore", "Singapore", "SG", "5604##", ("", "")),
        ],
    },
    "DE": {
        "country": "Germany",
        "native_country": "Deutschland",
        "style": "eu_after",
        "streets": [
            ("Friedrichstrasse", "Friedrichstraße"), ("Hauptstrasse", "Hauptstraße"),
            ("Berliner Strasse", "Berliner Straße"), ("Gartenstrasse", "Gartenstraße"),
            ("Bahnhofstrasse", "Bahnhofstraße"), ("Schillerstrasse", "Schillerstraße"),
            ("Goethestrasse", "Goethestraße"), ("Lindenstrasse", "Lindenstraße"),
        ],
        "cities": [
            ("Berlin", "Berlin", "Berlin", "Berlin", "BE", "101##", ("", "")),
            ("Munich", "München", "Bavaria", "Bayern", "BY", "803##", ("", "")),
            ("Frankfurt", "Frankfurt am Main", "Hesse", "Hessen", "HE", "603##", ("", "")),
            ("Hamburg", "Hamburg", "Hamburg", "Hamburg", "HH", "200##", ("", "")),
            ("Cologne", "Köln", "North Rhine-Westphalia", "Nordrhein-Westfalen", "NW", "506##", ("", "")),
        ],
    },
    "FR": {
        "country": "France",
        "style": "fr",
        "streets": [
            ("Rue de Rivoli", "Rue de Rivoli"), ("Avenue Victor Hugo", "Avenue Victor Hugo"),
            ("Rue Jean Jaures", "Rue Jean Jaurès"), ("Boulevard Voltaire", "Boulevard Voltaire"),
            ("Rue Pasteur", "Rue Pasteur"), ("Rue de la Republique", "Rue de la République"),
        ],
        "cities": [
            ("Paris", "Paris", "Ile-de-France", "Île-de-France", "IDF", "750##", ("", "")),
            ("Lyon", "Lyon", "Auvergne-Rhone-Alpes", "Auvergne-Rhône-Alpes", "ARA", "6900#", ("", "")),
            ("Marseille", "Marseille", "Provence-Alpes-Cote d'Azur", "Provence-Alpes-Côte d'Azur", "PAC", "1300#", ("", "")),
            ("Toulouse", "Toulouse", "Occitanie", "Occitanie", "OCC", "310##", ("", "")),
            ("Bordeaux", "Bordeaux", "Nouvelle-Aquitaine", "Nouvelle-Aquitaine", "NAQ", "330##", ("", "")),
        ],
    },
    "ES": {
        "country": "Spain",
        "native_country": "España",
        "style": "eu_after",
        "streets": [
            ("Calle Mayor", "Calle Mayor"), ("Calle de Alcala", "Calle de Alcalá"),
            ("Avenida Diagonal", "Avenida Diagonal"), ("Calle Gran Via", "Calle Gran Vía"),
            ("Calle de Serrano", "Calle de Serrano"), ("Paseo de la Castellana", "Paseo de la Castellana"),
        ],
        "cities": [
            ("Madrid", "Madrid", "Madrid", "Madrid", "MD", "280##", ("", "")),
            ("Barcelona", "Barcelona", "Catalonia", "Cataluña", "CT", "080##", ("", "")),
            ("Valencia", "Valencia", "Valencia", "Comunidad Valenciana", "VC", "460##", ("", "")),
            ("Seville", "Sevilla", "Andalusia", "Andalucía", "AN", "410##", ("", "")),
        ],
    },
    "BR": {
        "country": "Brazil",
        "native_country": "Brasil",
        "style": "eu_after",
        "streets": [
            ("Avenida Paulista", "Avenida Paulista"), ("Rua Augusta", "Rua Augusta"),
            ("Rua das Flores", "Rua das Flores"), ("Avenida Atlantica", "Avenida Atlântica"),
            ("Rua XV de Novembro", "Rua XV de Novembro"), ("Avenida Brasil", "Avenida Brasil"),
        ],
        "cities": [
            ("Sao Paulo", "São Paulo", "Sao Paulo", "São Paulo", "SP", "013##-###", ("", "")),
            ("Rio de Janeiro", "Rio de Janeiro", "Rio de Janeiro", "Rio de Janeiro", "RJ", "220##-###", ("", "")),
            ("Curitiba", "Curitiba", "Parana", "Paraná", "PR", "800##-###", ("", "")),
            ("Belo Horizonte", "Belo Horizonte", "Minas Gerais", "Minas Gerais", "MG", "301##-###", ("", "")),
        ],
    },
    "IT": {
        "country": "Italy",
        "native_country": "Italia",
        "style": "eu_after",
        "streets": [
            "Via Roma", "Via Garibaldi", "Via Dante", "Corso Italia", "Via Mazzini", "Via Verdi",
        ],
        "cities": [
            ("Milan", "Milano", "Lombardy", "Lombardia", "MI", "201##", ("", "")),
            ("Rome", "Roma", "Lazio", "Lazio", "RM", "001##", ("", "")),
            ("Turin", "Torino", "Piedmont", "Piemonte", "TO", "101##", ("", "")),
            ("Florence", "Firenze", "Tuscany", "Toscana", "FI", "501##", ("", "")),
        ],
    },
    "NL": {
        "country": "Netherlands",
        "native_country": "Nederland",
        "style": "eu_after",
        "streets": [
            "Keizersgracht", "Prinsengracht", "Herengracht", "Damrak", "Overtoom", "Coolsingel",
        ],
        "cities": [
            ("Amsterdam", "Amsterdam", "North Holland", "Noord-Holland", "NH", "101# @@", ("", "")),
            ("Rotterdam", "Rotterdam", "South Holland", "Zuid-Holland", "ZH", "301# @@", ("", "")),
            ("Utrecht", "Utrecht", "Utrecht", "Utrecht", "UT", "351# @@", ("", "")),
            ("Eindhoven", "Eindhoven", "North Brabant", "Noord-Brabant", "NB", "561# @@", ("", "")),
        ],
    },
    "RU": {
        "country": "Russia",
        "native_country": "Россия",
        "style": "ru",
        "streets": [
            ("Tverskaya St", "ул. Тверская"), ("Leninsky Ave", "Ленинский пр-т"),
            ("Nevsky Ave", "Невский пр-т"), ("Arbat St", "ул. Арбат"),
            ("Mira Ave", "пр-т Мира"), ("Sadovaya St", "ул. Садовая"),
        ],
        "cities": [
            ("Moscow", "Москва", "Moscow", "Москва", "MOW", "101###", ("", "")),
            ("Saint Petersburg", "Санкт-Петербург", "Saint Petersburg", "Санкт-Петербург", "SPE", "191###", ("", "")),
            ("Novosibirsk", "Новосибирск", "Novosibirsk Oblast", "Новосибирская область", "NVS", "630###", ("", "")),
            ("Kazan", "Казань", "Tatarstan", "Республика Татарстан", "TA", "420###", ("", "")),
        ],
    },
    "IN": {
        "country": "India",
        "style": "generic",
        "streets": [
            "MG Road", "Linking Road", "Indiranagar 100 Feet Rd", "Connaught Place",
            "Park Street", "Banjara Hills Rd", "Anna Salai", "FC Road",
        ],
        "cities": [
            ("Mumbai", "Mumbai", "Maharashtra", "Maharashtra", "MH", "4000##", ("", "")),
            ("Bengaluru", "Bengaluru", "Karnataka", "Karnataka", "KA", "5600##", ("", "")),
            ("New Delhi", "New Delhi", "Delhi", "Delhi", "DL", "1100##", ("", "")),
            ("Hyderabad", "Hyderabad", "Telangana", "Telangana", "TS", "5000##", ("", "")),
            ("Pune", "Pune", "Maharashtra", "Maharashtra", "MH", "4110##", ("", "")),
        ],
    },
    "SE": {
        "country": "Sweden",
        "native_country": "Sverige",
        "style": "eu_after",
        "streets": [
            "Drottninggatan", "Kungsgatan", "Sveavagen", "Storgatan", "Ringvagen", "Strandvagen",
        ],
        "cities": [
            ("Stockholm", "Stockholm", "Stockholm", "Stockholms län", "AB", "111 ##", ("", "")),
            ("Gothenburg", "Göteborg", "Vastra Gotaland", "Västra Götalands län", "O", "411 ##", ("", "")),
            ("Malmo", "Malmö", "Skane", "Skåne län", "M", "211 ##", ("", "")),
        ],
    },
    "PL": {
        "country": "Poland",
        "native_country": "Polska",
        "style": "eu_after",
        "streets": [
            ("ul. Marszalkowska", "ul. Marszałkowska"), ("ul. Florianska", "ul. Floriańska"),
            ("ul. Dluga", "ul. Długa"), ("ul. Piotrkowska", "ul. Piotrkowska"), ("ul. Lipowa", "ul. Lipowa"),
        ],
        "cities": [
            ("Warsaw", "Warszawa", "Masovia", "Mazowieckie", "MZ", "00-###", ("", "")),
            ("Krakow", "Kraków", "Lesser Poland", "Małopolskie", "MA", "31-###", ("", "")),
            ("Wroclaw", "Wrocław", "Lower Silesia", "Dolnośląskie", "DS", "50-###", ("", "")),
            ("Gdansk", "Gdańsk", "Pomerania", "Pomorskie", "PM", "80-###", ("", "")),
        ],
    },
    "VN": {
        "country": "Vietnam",
        "native_country": "Việt Nam",
        "style": "generic",
        "streets": [
            ("Le Loi Street", "Đường Lê Lợi"), ("Nguyen Hue Street", "Đường Nguyễn Huệ"),
            ("Tran Hung Dao Street", "Đường Trần Hưng Đạo"), ("Hai Ba Trung Street", "Đường Hai Bà Trưng"),
        ],
        "cities": [
            ("Ho Chi Minh City", "TP. Hồ Chí Minh", "Ho Chi Minh", "TP. Hồ Chí Minh", "SG", "700###", ("", "")),
            ("Hanoi", "Hà Nội", "Hanoi", "Hà Nội", "HN", "100###", ("", "")),
            ("Da Nang", "Đà Nẵng", "Da Nang", "Đà Nẵng", "DN", "550###", ("", "")),
        ],
    },
    "TH": {
        "country": "Thailand",
        "native_country": "ประเทศไทย",
        "style": "generic",
        "streets": [
            ("Sukhumvit Road", "ถนนสุขุมวิท"), ("Silom Road", "ถนนสีลม"),
            ("Rama IV Road", "ถนนพระราม 4"), ("Nimmanhaemin Road", "ถนนนิมมานเหมินท์"),
        ],
        "cities": [
            ("Bangkok", "กรุงเทพมหานคร", "Bangkok", "กรุงเทพมหานคร", "10", "101##", ("", "")),
            ("Chiang Mai", "เชียงใหม่", "Chiang Mai", "เชียงใหม่", "50", "502##", ("", "")),
            ("Phuket", "ภูเก็ต", "Phuket", "ภูเก็ต", "83", "830##", ("", "")),
        ],
    },
    "ID": {
        "country": "Indonesia",
        "style": "generic",
        "streets": [
            "Jl. Jenderal Sudirman", "Jl. M.H. Thamrin", "Jl. Asia Afrika", "Jl. Malioboro", "Jl. Diponegoro",
        ],
        "cities": [
            ("Jakarta", "Jakarta", "DKI Jakarta", "DKI Jakarta", "JK", "101##", ("", "")),
            ("Surabaya", "Surabaya", "East Java", "Jawa Timur", "JI", "601##", ("", "")),
            ("Bandung", "Bandung", "West Java", "Jawa Barat", "JB", "401##", ("", "")),
            ("Denpasar", "Denpasar", "Bali", "Bali", "BA", "801##", ("", "")),
        ],
    },
    "TR": {
        "country": "Turkey",
        "native_country": "Türkiye",
        "style": "eu_after",
        "streets": [
            ("Istiklal Caddesi", "İstiklal Caddesi"), ("Bagdat Caddesi", "Bağdat Caddesi"),
            ("Ataturk Bulvari", "Atatürk Bulvarı"), ("Cumhuriyet Caddesi", "Cumhuriyet Caddesi"),
        ],
        "cities": [
            ("Istanbul", "İstanbul", "Istanbul", "İstanbul", "34", "34###", ("", "")),
            ("Ankara", "Ankara", "Ankara", "Ankara", "06", "06###", ("", "")),
            ("Izmir", "İzmir", "Izmir", "İzmir", "35", "35###", ("", "")),
        ],
    },
    # Dedicated geographically accurate profiles for all 23 aliased countries
    "AT": {
        "country": "Austria",
        "native_country": "Österreich",
        "style": "eu_after",
        "streets": [("Mariahilfer Strasse", "Mariahilfer Straße"), ("Kartner Strasse", "Kärntner Straße"), ("Hauptstrasse", "Hauptstraße")],
        "cities": [
            ("Vienna", "Wien", "Vienna", "Wien", "9", "10##", ("", "")),
            ("Graz", "Graz", "Styria", "Steiermark", "6", "80##", ("", "")),
            ("Salzburg", "Salzburg", "Salzburg", "Salzburg", "5", "50##", ("", "")),
        ],
    },
    "CH": {
        "country": "Switzerland",
        "native_country": "Schweiz",
        "style": "eu_after",
        "streets": ["Bahnhofstrasse", "Seestrasse", "Rue du Rhone", "Marktgasse"],
        "cities": [
            ("Zurich", "Zürich", "Zurich", "Zürich", "ZH", "80##", ("", "")),
            ("Geneva", "Genève", "Geneva", "Genève", "GE", "12##", ("", "")),
            ("Basel", "Basel", "Basel-Stadt", "Basel-Stadt", "BS", "40##", ("", "")),
            ("Bern", "Bern", "Bern", "Bern", "BE", "30##", ("", "")),
        ],
    },
    "LI": {
        "country": "Liechtenstein",
        "style": "eu_after",
        "streets": ["Staedtle", "Landstrasse", "Aeulestrasse"],
        "cities": [("Vaduz", "Vaduz", "Vaduz", "Vaduz", "11", "9490", ("", "")), ("Schaan", "Schaan", "Schaan", "Schaan", "07", "9494", ("", ""))],
    },
    "BE": {
        "country": "Belgium",
        "style": "fr",
        "streets": ["Rue Neuve", "Avenue Louise", "Meir", "Korenlei"],
        "cities": [
            ("Brussels", "Bruxelles", "Brussels", "Bruxelles", "BRU", "10##", ("", "")),
            ("Antwerp", "Antwerpen", "Antwerp", "Antwerpen", "VAN", "20##", ("", "")),
            ("Ghent", "Gent", "East Flanders", "Oost-Vlaanderen", "VOV", "90##", ("", "")),
        ],
    },
    "LU": {
        "country": "Luxembourg",
        "style": "fr",
        "streets": ["Avenue de la Liberte", "Grand-Rue", "Boulevard Royal"],
        "cities": [("Luxembourg", "Luxembourg", "Luxembourg", "Luxembourg", "LU", "1###", ("", ""))],
    },
    "MC": {
        "country": "Monaco",
        "style": "fr",
        "streets": ["Boulevard des Moulins", "Avenue de Monte-Carlo", "Rue Grimaldi"],
        "cities": [("Monaco", "Monaco", "Monaco", "Monaco", "MC", "98000", ("", ""))],
    },
    "MX": {
        "country": "Mexico",
        "native_country": "México",
        "style": "eu_after",
        "streets": ["Av. Paseo de la Reforma", "Av. Insurgentes Sur", "Calle Madero", "Av. Juarez"],
        "cities": [
            ("Mexico City", "Ciudad de México", "CDMX", "Ciudad de México", "CMX", "06###", ("", "")),
            ("Guadalajara", "Guadalajara", "Jalisco", "Jalisco", "JAL", "44###", ("", "")),
            ("Monterrey", "Monterrey", "Nuevo Leon", "Nuevo León", "NLE", "64###", ("", "")),
        ],
    },
    "AR": {
        "country": "Argentina",
        "style": "eu_after",
        "streets": ["Av. Corrientes", "Av. Santa Fe", "Calle Florida", "Av. Libertador"],
        "cities": [
            ("Buenos Aires", "Buenos Aires", "Buenos Aires", "Buenos Aires", "C", "14##", ("", "")),
            ("Cordoba", "Córdoba", "Cordoba", "Córdoba", "X", "50##", ("", "")),
        ],
    },
    "CO": {
        "country": "Colombia",
        "style": "eu_after",
        "streets": ["Carrera 7", "Calle 85", "Avenida El Dorado", "Carrera 43A"],
        "cities": [
            ("Bogota", "Bogotá", "Bogota", "Bogotá", "DC", "110###", ("", "")),
            ("Medellin", "Medellín", "Antioquia", "Antioquia", "ANT", "050###", ("", "")),
        ],
    },
    "CL": {
        "country": "Chile",
        "style": "eu_after",
        "streets": ["Av. Providencia", "Av. Apoquindo", "Calle Huerfanos"],
        "cities": [("Santiago", "Santiago", "Santiago Metropolitan", "Región Metropolitana", "RM", "750####", ("", ""))],
    },
    "PE": {
        "country": "Peru",
        "native_country": "Perú",
        "style": "eu_after",
        "streets": ["Av. Javier Prado", "Av. Arequipa", "Av. Larco"],
        "cities": [("Lima", "Lima", "Lima", "Lima", "LMA", "150##", ("", ""))],
    },
    "PT": {
        "country": "Portugal",
        "style": "eu_after",
        "streets": ["Avenida da Liberdade", "Rua Augusta", "Rua de Santa Catarina"],
        "cities": [
            ("Lisbon", "Lisboa", "Lisbon", "Lisboa", "11", "1100-###", ("", "")),
            ("Porto", "Porto", "Porto", "Porto", "13", "4000-###", ("", "")),
        ],
    },
    "NZ": {
        "country": "New Zealand",
        "style": "us",
        "streets": ["Queen Street", "Lambton Quay", "Ponsonby Road", "Colombo Street"],
        "cities": [
            ("Auckland", "Auckland", "Auckland", "Auckland", "AUK", "10##", ("", "")),
            ("Wellington", "Wellington", "Wellington", "Wellington", "WGN", "60##", ("", "")),
            ("Christchurch", "Christchurch", "Canterbury", "Canterbury", "CAN", "80##", ("", "")),
        ],
    },
    "IE": {
        "country": "Ireland",
        "style": "uk",
        "streets": ["Grafton Street", "O'Connell Street", "Baggot Street", "St Patrick's Street"],
        "cities": [
            ("Dublin", "Dublin", "Dublin", "Dublin", "D", "D02 @#@@", ("", "")),
            ("Cork", "Cork", "Cork", "Cork", "CO", "T12 @#@@", ("", "")),
        ],
    },
    "MO": {
        "country": "Macau",
        "native_country": "澳門",
        "style": "hk",
        "streets": [("Avenida de Almeida Ribeiro", "新馬路"), ("Avenida da Praia Grande", "南灣大馬路")],
        "cities": [("Macau", "澳門", "Macau", "澳門", "MO", "999078", ("Macau Peninsula", "澳門半島"))],
    },
    "MY": {
        "country": "Malaysia",
        "style": "generic",
        "streets": ["Jalan Bukit Bintang", "Jalan Ampang", "Jalan Tun Razak", "Persiaran Gurney"],
        "cities": [
            ("Kuala Lumpur", "Kuala Lumpur", "Kuala Lumpur", "Kuala Lumpur", "14", "50###", ("", "")),
            ("George Town", "George Town", "Penang", "Pulau Pinang", "07", "10###", ("", "")),
            ("Johor Bahru", "Johor Bahru", "Johor", "Johor", "01", "80###", ("", "")),
        ],
    },
    "NO": {
        "country": "Norway",
        "native_country": "Norge",
        "style": "eu_after",
        "streets": ["Karl Johans gate", "Bogstadveien", "Storgata", "Bygdoy alle"],
        "cities": [
            ("Oslo", "Oslo", "Oslo", "Oslo", "03", "01##", ("", "")),
            ("Bergen", "Bergen", "Vestland", "Vestland", "46", "50##", ("", "")),
        ],
    },
    "DK": {
        "country": "Denmark",
        "native_country": "Danmark",
        "style": "eu_after",
        "streets": ["Bredgade", "Vesterbrogade", "Ostergade", "Strondvejen"],
        "cities": [
            ("Copenhagen", "København", "Capital Region", "Region Hovedstaden", "84", "11##", ("", "")),
            ("Aarhus", "Aarhus", "Central Denmark", "Region Midtjylland", "82", "80##", ("", "")),
        ],
    },
    "FI": {
        "country": "Finland",
        "native_country": "Suomi",
        "style": "eu_after",
        "streets": ["Mannerheimintie", "Aleksanterinkatu", "Esplanadi", "Hameenkatu"],
        "cities": [
            ("Helsinki", "Helsinki", "Uusimaa", "Uusimaa", "18", "001##", ("", "")),
            ("Tampere", "Tampere", "Pirkanmaa", "Pirkanmaa", "11", "331##", ("", "")),
        ],
    },
    "UA": {
        "country": "Ukraine",
        "native_country": "Україна",
        "style": "ru",
        "streets": [("Khreshchatyk St", "вул. Хрещатик"), ("Shevchenko Blvd", "бул. Тараса Шевченка"), ("Svobody Ave", "пр-т Свободи")],
        "cities": [
            ("Kyiv", "Київ", "Kyiv", "Київ", "30", "01###", ("", "")),
            ("Lviv", "Львів", "Lviv Oblast", "Львівська область", "46", "79###", ("", "")),
        ],
    },
    "BY": {
        "country": "Belarus",
        "native_country": "Беларусь",
        "style": "ru",
        "streets": [("Nezavisimosti Ave", "пр-т Независимости"), ("Pobediteley Ave", "пр-т Победителей")],
        "cities": [("Minsk", "Минск", "Minsk", "Минск", "HM", "220###", ("", ""))],
    },
    "KZ": {
        "country": "Kazakhstan",
        "native_country": "Қазақстан",
        "style": "ru",
        "streets": [("Abay Ave", "пр-т Абая"), ("Dostyk Ave", "пр-т Достык"), ("Turan Ave", "пр-т Туран")],
        "cities": [
            ("Almaty", "Алматы", "Almaty", "Алматы", "ALA", "050###", ("", "")),
            ("Astana", "Астана", "Astana", "Астана", "AST", "010###", ("", "")),
        ],
    },
    "PH": {
        "country": "Philippines",
        "style": "generic",
        "streets": ["Ayala Avenue", "Makati Avenue", "Ortigas Avenue", "Osmena Boulevard"],
        "cities": [
            ("Manila", "Manila", "Metro Manila", "Metro Manila", "00", "10##", ("", "")),
            ("Makati", "Makati", "Metro Manila", "Metro Manila", "00", "12##", ("", "")),
            ("Cebu City", "Cebu City", "Cebu", "Cebu", "CEB", "60##", ("", "")),
        ],
    },
}


def _fill_postal_pattern(pattern: str) -> str:
    out: list[str] = []
    for ch in pattern:
        if ch == "#":
            out.append(str(secrets.randbelow(10)))
        elif ch == "@":
            out.append(secrets.choice(_POSTAL_LETTERS))
        else:
            out.append(ch)
    return "".join(out)


def generate_address(
    country_code: str = "US",
    *,
    preferred_city: str = "",
    country_name: str = "",
) -> dict[str, str]:
    """Generate a realistic localized address matching `country_code` (and `preferred_city` when curated)."""
    cc = re.sub(r"[^A-Za-z]", "", str(country_code or "")).upper()[:2]
    if len(cc) != 2:
        cc = "US"
    profile = _ADDRESS_PROFILES.get(cc) or _ADDRESS_PROFILES["US"]
    matched_known = cc in _ADDRESS_PROFILES

    cities = profile["cities"]
    chosen_city = None
    pref_slug = _ascii_slug(preferred_city)
    if pref_slug and matched_known:
        exact_matches = [entry for entry in cities if _ascii_slug(entry[0]) == pref_slug]
        if exact_matches:
            chosen_city = secrets.choice(exact_matches)
        elif len(pref_slug) >= 4:
            partial_matches = [
                entry
                for entry in cities
                if (c_slug := _ascii_slug(entry[0])) and (pref_slug in c_slug or c_slug in pref_slug)
            ]
            if partial_matches:
                chosen_city = secrets.choice(partial_matches)
    if chosen_city is None:
        chosen_city = secrets.choice(cities)

    city_ascii, city_native, state_ascii, state_native, state_code, postal_pat, district_pair = chosen_city
    if not matched_known:
        clean_pref_city = _ascii_title(preferred_city, fallback="") if str(preferred_city or "").strip() else ""
        if clean_pref_city:
            city_ascii = clean_pref_city
            city_native = str(preferred_city).strip()
        state_ascii = ""
        state_native = ""
        state_code = ""
        postal_pat = "#####"
        district_pair = ("", "")
        style = "generic"
    dist_ascii, dist_native = district_pair
    streets_by_state = profile.get("streets_by_state") if matched_known else None
    street_pool = (
        streets_by_state.get(state_code)
        if isinstance(streets_by_state, dict) and state_code in streets_by_state
        else profile["streets"]
    )
    raw_street = secrets.choice(street_pool)
    if isinstance(raw_street, tuple):
        st_ascii, st_native = raw_street
    else:
        st_ascii, st_native = raw_street, raw_street

    postal = _fill_postal_pattern(postal_pat)
    if matched_known:
        style = str(profile.get("style") or "us")
    eff_country = (
        str(profile["country"])
        if matched_known
        else (str(country_name or "").strip() or cc)
    )
    eff_native_country = str(profile.get("native_country") or eff_country) if matched_known else eff_country
    eff_cc = cc

    num = secrets.randbelow(890) + 12
    floor = secrets.randbelow(16) + 2
    unit_num = floor * 100 + secrets.randbelow(12) + 1
    unit_letter = secrets.choice(["A", "B", "C", "D"])
    street2 = ""

    if style == "jp":
        chome = secrets.randbelow(6) + 1
        ban = secrets.randbelow(28) + 1
        go = secrets.randbelow(18) + 1
        street = f"{chome}-{ban}-{go} {st_ascii}, {dist_ascii}"
        street2 = f"Room {unit_num}"
        native_street = f"{dist_native}{st_native}{chome}-{ban}-{go}"
        full_addr = f"{street}, {street2}, {city_ascii} {postal}, {eff_country}"
        native_full = f"〒{postal} {state_native}{native_street} {unit_num}号室"
    elif style == "kr":
        street = f"{num} {st_ascii}, {dist_ascii}"
        street2 = f"Apt {unit_num}"
        native_street = f"{dist_native} {st_native} {num}"
        full_addr = f"{street}, {street2}, {city_ascii} {postal}, {eff_country}"
        native_full = f"{state_native} {native_street} {unit_num}호 ({postal})"
    elif style == "cn":
        street = f"No. {num} {st_ascii}, {dist_ascii}"
        street2 = f"Room {unit_num}"
        native_street = f"{dist_native}{st_native}{num}号"
        full_addr = f"{street}, {street2}, {city_ascii}, {state_ascii} {postal}, {eff_country}"
        native_full = f"{state_native}{'' if state_native == city_native else city_native}{native_street} {unit_num}室 ({postal})"
    elif style == "tw":
        street = f"No. {num}, {st_ascii}, {dist_ascii}"
        street2 = f"{floor}F"
        native_street = f"{dist_native}{st_native}{num}號"
        full_addr = f"{street}, {street2}, {city_ascii} {postal}, {eff_country}"
        native_full = f"{postal} {city_native}{native_street}{floor}樓"
    elif style == "hk":
        street = f"{num} {st_ascii}, {dist_ascii}"
        street2 = f"Flat {unit_letter}, {floor}/F"
        native_street = f"{dist_native}{st_native}{num}號"
        full_addr = f"{street2}, {street}, {city_ascii}, {eff_country}"
        native_full = f"{eff_native_country}{native_street}{floor}樓{unit_letter}室"
    elif style == "sg":
        blk = secrets.randbelow(750) + 101
        street = f"Blk {blk} {st_ascii}"
        street2 = f"#{floor:02d}-{secrets.randbelow(30) + 1:02d}"
        native_street = street
        full_addr = f"{street} {street2}, {city_ascii} {postal}"
        native_full = full_addr
    elif style == "ru":
        street = f"{st_ascii}, {num}"
        street2 = f"Apt {unit_num}"
        native_street = f"{st_native}, д. {num}"
        full_addr = f"{street}, {street2}, {city_ascii}, {postal}, {eff_country}"
        native_full = f"{postal}, {city_native}, {native_street}, кв. {unit_num}"
    elif style == "eu_after":
        street = f"{st_ascii} {num}"
        street2 = f"Apt {floor}{unit_letter}" if secrets.randbelow(2) == 0 else ""
        native_street = f"{st_native} {num}"
        s2_part = f", {street2}" if street2 else ""
        full_addr = f"{street}{s2_part}, {postal} {city_ascii}, {eff_country}"
        native_full = f"{native_street}{s2_part}, {postal} {city_native}, {eff_native_country}"
    elif style == "fr":
        street = f"{num} {st_ascii}"
        street2 = f"Apt {floor}{unit_letter}" if secrets.randbelow(2) == 0 else ""
        native_street = f"{num} {st_native}"
        s2_part = f", {street2}" if street2 else ""
        full_addr = f"{street}{s2_part}, {postal} {city_ascii}, {eff_country}"
        native_full = f"{native_street}{s2_part}, {postal} {city_native}, {eff_native_country}"
    elif style == "uk":
        street = f"{num} {st_ascii}"
        street2 = f"Flat {floor}{unit_letter}" if secrets.randbelow(2) == 0 else ""
        native_street = street
        s2_part = f", {street2}" if street2 else ""
        full_addr = f"{street}{s2_part}, {city_ascii}, {postal}, {eff_country}"
        native_full = full_addr
    elif style == "generic":
        street = f"{num} {st_ascii}"
        street2 = f"Unit {floor}{unit_letter}" if secrets.randbelow(2) == 0 else ""
        native_street = f"{num} {st_native}"
        s2_part = f", {street2}" if street2 else ""
        st_part = f", {state_ascii} {postal}" if state_ascii else f" {postal}"
        full_addr = f"{street}{s2_part}, {city_ascii}{st_part}, {eff_country}"
        native_full = f"{native_street}{s2_part}, {city_native} {postal}, {eff_native_country}"
    else:  # "us" (US / CA / AU / NZ)
        street = f"{num} {st_ascii}"
        street2 = f"Apt {floor}{unit_letter}" if secrets.randbelow(2) == 0 else ""
        native_street = street
        s2_part = f", {street2}" if street2 else ""
        full_addr = f"{street}{s2_part}, {city_ascii}, {state_code} {postal}, {eff_country}"
        native_full = f"{native_street}{s2_part}, {city_native}, {state_code} {postal}, {eff_native_country}"

    return {
        "street": street,
        "street2": street2,
        "city": city_ascii,
        "state": state_ascii,
        "state_code": state_code,
        "postal_code": postal,
        "country": eff_country,
        "country_code": eff_cc,
        "full_address": full_addr,
        "native_street": native_street,
        "native_city": city_native,
        "native_state": state_native,
        "native_full_address": native_full,
    }


def resolve_locale_pool(country_code: str) -> tuple[str, dict[str, Any]]:
    """Resolve an ISO alpha-2 country code to `(normalized_cc, pool_dict)`."""
    cc = re.sub(r"[^A-Za-z]", "", str(country_code or "")).upper()[:2]
    if not cc or len(cc) != 2:
        cc = "US"
    pool_key = cc if cc in _LOCALE_PROFILES else _COUNTRY_TO_POOL.get(cc, "US")
    return cc, _LOCALE_PROFILES[pool_key]


def generate_identity(
    *,
    country_code: str = "US",
    locale: str = "",
    country: str = "",
    city: str = "",
    exit_ip: str = "",
    geo_source: str = "explicit",
    gender: str = "any",
    min_age: int = DEFAULT_MIN_AGE,
    max_age: int = DEFAULT_MAX_AGE,
    count: int = 1,
    username_min_length: int = 6,
    username_max_length: int = 16,
    username_style: str = "auto",
    allow_underscore: bool = True,
    allow_dot: bool = False,
    reference_date: _dt.date | None = None,
) -> dict[str, Any]:
    """Generate one or more locale-matched identities (username, name, 18–30 birth date, localized address)."""
    if isinstance(count, bool):
        raise IdentityGenerationError("count 必须为整数")
    try:
        amount = int(count if count is not None else 1)
    except (TypeError, ValueError) as exc:
        raise IdentityGenerationError("count 必须为整数") from exc
    if amount < 1 or amount > MAX_COUNT:
        raise IdentityGenerationError(f"count 需在 1–{MAX_COUNT} 之间")

    if isinstance(username_min_length, bool) or isinstance(username_max_length, bool):
        raise IdentityGenerationError("用户名长度限制必须为整数")
    try:
        u_min = int(username_min_length if username_min_length is not None else 6)
        u_max = int(username_max_length if username_max_length is not None else 16)
    except (TypeError, ValueError) as exc:
        raise IdentityGenerationError("用户名长度限制必须为整数") from exc
    if u_min < MIN_USERNAME_LEN or u_max > MAX_USERNAME_LEN or u_min > u_max:
        raise IdentityGenerationError(
            f"用户名长度需满足 {MIN_USERNAME_LEN} <= username_min_length <= username_max_length <= {MAX_USERNAME_LEN}"
        )

    g_req = str(gender or "any").strip().lower()
    if g_req not in ("any", "male", "female"):
        raise IdentityGenerationError("gender 仅支持 any / male / female")

    u_style = str(username_style or "auto").strip().lower()
    if u_style not in ("auto", "alnum", "underscore", "dot"):
        raise IdentityGenerationError("username_style 仅支持 auto / alnum / underscore / dot")

    raw_cc = str(country_code or "").strip()
    if raw_cc and not re.fullmatch(r"[A-Za-z]{2}", raw_cc):
        raise IdentityGenerationError(f"country_code 格式无效：{country_code!r}（需为 2 位 ISO 国家码，如 US、JP、DE）")

    cc, pool = resolve_locale_pool(raw_cc or "US")
    eff_locale = str(locale or "").strip() or str(pool["locale"])
    addr_profile_country = str((_ADDRESS_PROFILES.get(cc) or {}).get("country") or "")
    eff_country = str(country or "").strip() or addr_profile_country or (str(pool["country"]) if cc in _LOCALE_PROFILES else cc)

    identities: list[dict[str, Any]] = []
    seen_usernames: set[str] = set()
    attempts = 0
    while len(identities) < amount:
        attempts += 1
        if attempts > 500:
            raise IdentityGenerationError("无法在当前用户名长度约束下生成足够多的唯一用户名，请放宽限制")
        picked_gender = secrets.choice(["male", "female"]) if g_req == "any" else g_req
        first_raw, first_native = secrets.choice(pool[picked_gender])
        last_raw, last_native = secrets.choice(pool["surnames"])
        first_ascii = _ascii_title(first_raw)
        last_ascii = _ascii_title(last_raw)
        full_ascii = f"{first_ascii} {last_ascii}"

        sep = str(pool.get("native_sep", " "))
        if pool.get("native_order") == "family_first":
            native_full = f"{last_native}{sep}{first_native}"
        else:
            native_full = f"{first_native}{sep}{last_native}"

        dob, age = generate_birth_date(
            min_age=min_age,
            max_age=max_age,
            reference_date=reference_date,
        )
        username = _build_username(
            first_ascii,
            last_ascii,
            dob.year,
            min_len=u_min,
            max_len=u_max,
            style=u_style,
            allow_underscore=bool(allow_underscore),
            allow_dot=bool(allow_dot),
        )
        if username in seen_usernames:
            continue
        seen_usernames.add(username)
        addr = generate_address(cc, preferred_city=city, country_name=eff_country)
        identities.append(
            {
                "username": username,
                "first_name": first_ascii,
                "last_name": last_ascii,
                "full_name": full_ascii,
                "native_first_name": first_native,
                "native_last_name": last_native,
                "native_full_name": native_full,
                "gender": picked_gender,
                "birth_date": dob.isoformat(),
                "birth_year": dob.year,
                "birth_month": dob.month,
                "birth_day": dob.day,
                "birth_date_us": f"{dob.month:02d}/{dob.day:02d}/{dob.year:04d}",
                "birth_date_eu": f"{dob.day:02d}/{dob.month:02d}/{dob.year:04d}",
                "age": age,
                "address": addr,
                "country_code": cc,
                "locale": eff_locale,
            }
        )

    return {
        "identity": identities[0],
        "identities": identities,
        "count": len(identities),
        "country_code": cc,
        "country": eff_country,
        "locale": eff_locale,
        "exit_ip": str(exit_ip or ""),
        "geo_source": geo_source,
    }


def tool_schema() -> dict[str, Any]:
    return {
        "name": "identity_generate",
        "description": (
            "Generate locale-authentic random user identities — username, first/last/full name (ASCII and "
            "native script), valid birth date (age 18–30 by default), AND a localized street/city/state/"
            "postal address — automatically matched to the current proxy exit IP's country and city. "
            "Use this for any sign-up, billing/profile form, or batch registration flow instead of "
            "inventing names, usernames, birthdays, or addresses inline."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "browser_id": {
                    "type": "string",
                    "description": "Optional browser/session id whose active proxy exit IP geo_profile should be used (default 'default').",
                },
                "country_code": {
                    "type": "string",
                    "description": "Optional ISO 3166-1 alpha-2 country override (e.g. 'US', 'JP', 'GB', 'DE', 'KR', 'SG', 'CN', 'TW'). Omit to auto-detect from the current proxy exit IP.",
                },
                "city": {
                    "type": "string",
                    "description": "Optional city hint (e.g. 'Seattle', 'Osaka', 'Berlin'). Omit to auto-match the proxy exit IP's city when available.",
                },
                "gender": {
                    "type": "string",
                    "enum": ["any", "male", "female"],
                    "description": "Preferred gender for given names (default 'any').",
                },
                "min_age": {
                    "type": "integer",
                    "description": f"Minimum completed age in years ({MIN_ALLOWED_AGE}–{MAX_ALLOWED_AGE}, default {DEFAULT_MIN_AGE}).",
                },
                "max_age": {
                    "type": "integer",
                    "description": f"Maximum completed age in years ({MIN_ALLOWED_AGE}–{MAX_ALLOWED_AGE}, default {DEFAULT_MAX_AGE}).",
                },
                "count": {
                    "type": "integer",
                    "description": f"How many distinct identities to generate (1–{MAX_COUNT}, default 1).",
                },
                "username_min_length": {
                    "type": "integer",
                    "description": f"Minimum username length ({MIN_USERNAME_LEN}–{MAX_USERNAME_LEN}, default 6).",
                },
                "username_max_length": {
                    "type": "integer",
                    "description": f"Maximum username length ({MIN_USERNAME_LEN}–{MAX_USERNAME_LEN}, default 16).",
                },
                "username_style": {
                    "type": "string",
                    "enum": ["auto", "alnum", "underscore", "dot"],
                    "description": "Username format: 'auto' (default, lowercase letters/digits/optional underscore), 'alnum' (strictly letters+digits), 'underscore', or 'dot'.",
                },
                "allow_underscore": {
                    "type": "boolean",
                    "description": "Allow '_' in auto username style (default true).",
                },
                "allow_dot": {
                    "type": "boolean",
                    "description": "Allow '.' in auto username style (default false).",
                },
            },
        },
    }

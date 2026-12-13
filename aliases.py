"""Русские названия команд → варианты написания в источнике данных.
Дописывайте свои: ключ — как пишете вы (в нижнем регистре), значение — список вариантов."""

ALIASES: dict[str, list[str]] = {
    # Англия
    "арсенал": ["Arsenal"], "челси": ["Chelsea"], "ливерпуль": ["Liverpool"],
    "манчестер сити": ["Man City"], "ман сити": ["Man City"], "сити": ["Man City"],
    "манчестер юнайтед": ["Man United"], "ман юнайтед": ["Man United"], "мю": ["Man United"],
    "тоттенхэм": ["Tottenham"], "тоттенхем": ["Tottenham"], "ньюкасл": ["Newcastle"],
    "астон вилла": ["Aston Villa"], "брайтон": ["Brighton"], "вест хэм": ["West Ham"],
    "фулхэм": ["Fulham"], "брентфорд": ["Brentford"], "кристал пэлас": ["Crystal Palace"],
    "вулверхэмптон": ["Wolves"], "вулвз": ["Wolves"], "эвертон": ["Everton"],
    "борнмут": ["Bournemouth"], "ноттингем": ["Nott'm Forest", "Forest"], "лидс": ["Leeds"],
    "бернли": ["Burnley"], "сандерленд": ["Sunderland"], "лестер": ["Leicester"],
    "саутгемптон": ["Southampton"], "ипсвич": ["Ipswich"],
    "халл": ["Hull"], "галл": ["Hull"], "ковентри": ["Coventry"], "шеффилд юнайтед": ["Sheffield United"],
    # Чемпионшип (рус. и укр. написание)
    "уотфорд": ["Watford"], "вотфорд": ["Watford"], "болтон": ["Bolton"], "норвич": ["Norwich"],
    "норідж": ["Norwich"], "норидж": ["Norwich"], "линкольн": ["Lincoln"], "лінкольн": ["Lincoln"],
    "мидлсбро": ["Middlesbrough"], "мідлсбро": ["Middlesbrough"], "вест бромвич": ["West Brom"],
    "вест бром": ["West Brom"], "блэкберн": ["Blackburn"], "блекберн": ["Blackburn"], "сток": ["Stoke"],
    "сток сити": ["Stoke"], "миллуол": ["Millwall"], "міллволл": ["Millwall"], "миллволл": ["Millwall"],
    "куинз парк рейнджерс": ["QPR"], "кпр": ["QPR"], "квинз парк рейнджерс": ["QPR"],
    "суонси": ["Swansea"], "свонсі": ["Swansea"], "суонси сити": ["Swansea"], "кардифф": ["Cardiff"],
    "престон": ["Preston"], "бирмингем": ["Birmingham"], "бірмінгем": ["Birmingham"],
    "дерби": ["Derby"], "дербі": ["Derby"], "портсмут": ["Portsmouth"], "оксфорд": ["Oxford"],
    "бристоль": ["Bristol City"], "бристоль сити": ["Bristol City"], "шеффилд уэнсдей": ["Sheffield Weds"],
    "шеффілд венсдей": ["Sheffield Weds"], "шеффилд венсдей": ["Sheffield Weds"], "лутон": ["Luton"],
    "рексем": ["Wrexham"], "ротерем": ["Rotherham"], "чарльтон": ["Charlton"], "чарлтон": ["Charlton"],
    "плимут": ["Plymouth"], "барнсли": ["Barnsley"], "уиган": ["Wigan"], "віган": ["Wigan"],
    "болтон уондерерс": ["Bolton"], "хаддерсфилд": ["Huddersfield"], "стокпорт": ["Stockport"],
    "рединг": ["Reading"], "редінг": ["Reading"], "питерборо": ["Peterborough"],
    # украинское написание (Г вместо Х, Е вместо Э)
    "вест гем": ["West Ham"], "тоттенгем": ["Tottenham"], "фулгем": ["Fulham"], "евертон": ["Everton"],
    "кристал пелас": ["Crystal Palace"], "вулвергемптон": ["Wolves"], "лилль": ["Lille"], "лиль": ["Lille"],
    "ляйпциг": ["RB Leipzig", "Leipzig"], "гоффенгайм": ["Hoffenheim"],
    # Испания
    "реал": ["Real Madrid"], "реал мадрид": ["Real Madrid"], "барселона": ["Barcelona"],
    "барса": ["Barcelona"], "атлетико": ["Ath Madrid", "Atletico"], "атлетик": ["Ath Bilbao", "Bilbao"],
    "бетис": ["Betis"], "реал сосьедад": ["Sociedad", "Real Sociedad"], "вильярреал": ["Villarreal"],
    "севилья": ["Sevilla"], "валенсия": ["Valencia"], "жирона": ["Girona"], "сельта": ["Celta"],
    "осасуна": ["Osasuna"], "мальорка": ["Mallorca"], "хетафе": ["Getafe"],
    # Италия
    "интер": ["Inter"], "милан": ["Milan"], "ювентус": ["Juventus"], "наполи": ["Napoli"],
    "рома": ["Roma"], "лацио": ["Lazio"], "аталанта": ["Atalanta"], "фиорентина": ["Fiorentina"],
    "болонья": ["Bologna"], "торино": ["Torino"], "комо": ["Como"],
    "удинезе": ["Udinese"], "дженоа": ["Genoa"], "кальяри": ["Cagliari"], "лечче": ["Lecce"],
    "парма": ["Parma"], "сассуоло": ["Sassuolo"], "верона": ["Verona"], "пиза": ["Pisa"],
    "кремонезе": ["Cremonese"], "фрозиноне": ["Frosinone"], "сампдория": ["Sampdoria"],
    "палермо": ["Palermo"], "салернитана": ["Salernitana"], "специя": ["Spezia"], "бари": ["Bari"], "эмполи": ["Empoli"], "монца": ["Monza"], "венеция": ["Venezia"],
    # Германия
    "бавария": ["Bayern Munich", "Bayern"], "боруссия д": ["Dortmund"], "дортмунд": ["Dortmund"],
    "байер": ["Leverkusen"], "леверкузен": ["Leverkusen"], "лейпциг": ["RB Leipzig", "Leipzig"],
    "айнтрахт": ["Ein Frankfurt", "Frankfurt"], "штутгарт": ["Stuttgart"], "боруссия м": ["M'gladbach", "Gladbach"],
    "вольфсбург": ["Wolfsburg"], "фрайбург": ["Freiburg"], "вердер": ["Werder Bremen", "Werder"],
    "унион": ["Union Berlin"], "майнц": ["Mainz"], "хоффенхайм": ["Hoffenheim"],
    # Франция
    "псж": ["Paris SG"], "пари сен-жермен": ["Paris SG"], "марсель": ["Marseille"],
    "лион": ["Lyon"], "монако": ["Monaco"], "лилль": ["Lille"], "ницца": ["Nice"], "ланс": ["Lens"],
    "ренн": ["Rennes"], "страсбур": ["Strasbourg"],
    # Нидерланды, Португалия
    "аякс": ["Ajax"], "псв": ["PSV Eindhoven", "PSV"], "фейеноорд": ["Feyenoord"], "аз": ["AZ Alkmaar", "Alkmaar", "AZ"],
    "бенфика": ["Benfica"], "порту": ["Porto"], "спортинг": ["Sp Lisbon", "Sporting"], "брага": ["Sp Braga", "Braga"],
    "селтик": ["Celtic"], "рейнджерс": ["Rangers"], "галатасарай": ["Galatasaray"], "фенербахче": ["Fenerbahce"],
    "бешикташ": ["Besiktas"], "брюгге": ["Brugge", "Club Brugge"], "зальцбург": ["Salzburg"],
    "црвена звезда": ["Crvena Zvezda"], "олимпиакос": ["Olympiakos", "Olympiacos"], "славия": ["Slavia Praha"],
    "спарта": ["Sparta Praha"], "копенгаген": ["FC Kobenhavn", "Kobenhavn"], "янг бойз": ["Young Boys"],
    "динамо загреб": ["Dinamo Zagreb"],
    # Бельгия, Турция, Греция, Шотландия (названия как на football-data.co.uk)
    "андерлехт": ["Anderlecht"], "генк": ["Genk"], "гент": ["Gent"], "антверпен": ["Antwerp"],
    "юнион": ["St. Gilloise", "St Gilloise"], "юнион сент-жилуаз": ["St. Gilloise", "St Gilloise"],
    "стандард": ["Standard"], "серкль брюгге": ["Cercle Brugge"],
    "трабзонспор": ["Trabzonspor"], "башакшехир": ["Buyuksehyr", "Basaksehir"], "гёзтепе": ["Goztep"],
    "паок": ["PAOK"], "аек": ["AEK"], "панатинаикос": ["Panathinaikos"], "арис": ["Aris"],
    "абердин": ["Aberdeen"], "хартс": ["Hearts"], "хиберниан": ["Hibernian"],
    "мазервелл": ["Motherwell"], "мотервелл": ["Motherwell"], "мазервел": ["Motherwell"], "мотервел": ["Motherwell"],
    # Украина (названия как в API-Football; несколько вариантов на случай отличий)
    "шахтер": ["Shakhtar Donetsk", "Shakhtar"], "шахтар": ["Shakhtar Donetsk", "Shakhtar"],
    "динамо киев": ["Dynamo Kyiv", "Dinamo Kiev", "Dynamo Kiev", "Dinamo Kyiv"], "динамо кийв": ["Dynamo Kyiv", "Dinamo Kiev", "Dynamo Kiev", "Dinamo Kyiv"],
    "динамо": ["Dynamo Kyiv", "Dinamo Kiev", "Dynamo Kiev", "Dinamo Kyiv"], "полесье": ["Polissya", "Polissya Zhytomyr"],
    "полисся": ["Polissya", "Polissya Zhytomyr"], "кривбасс": ["Kryvbas", "Kryvbas KR"],
    "кривбас": ["Kryvbas", "Kryvbas KR"], "александрия": ["Oleksandriya", "Oleksandria"],
    "олександрия": ["Oleksandriya", "Oleksandria"], "заря": ["Zorya Luhansk", "Zorya"],
    "зоря": ["Zorya Luhansk", "Zorya"], "карпаты": ["Karpaty Lviv", "Karpaty"], "карпати": ["Karpaty Lviv", "Karpaty"],
    "рух": ["Rukh Lviv", "Rukh Vynnyky"], "лнз": ["LNZ Cherkasy", "LNZ-Lebedyn"], "верес": ["Veres Rivne", "Veres"],
    "колос": ["Kolos Kovalivka", "Kolos"], "оболонь": ["Obolon Kyiv", "Obolon"], "ворскла": ["Vorskla Poltava", "Vorskla"],
    "черноморец": ["Chornomorets Odesa", "Chornomorets"], "чорноморець": ["Chornomorets Odesa", "Chornomorets"],
    "металлист 1925": ["Metalist 1925", "Metalist 1925 Kharkiv"], "металист 1925": ["Metalist 1925", "Metalist 1925 Kharkiv"],
    "ингулец": ["Inhulets", "Inhulets Petrove"], "ингулець": ["Inhulets", "Inhulets Petrove"],
    "эпицентр": ["Epitsentr Kamianets-Podilskyi", "Epitsentr"], "епицентр": ["Epitsentr Kamianets-Podilskyi", "Epitsentr"],
    "кудровка": ["Kudrivka", "FC Kudrivka"], "кудривка": ["Kudrivka", "FC Kudrivka"],
}

_TR = dict(zip("абвгдеёзийклмнопрстуфыэ", "abvgdeeziyklmnoprstufye"))
_TR.update({"ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ю": "yu", "я": "ya",
            "ъ": "", "ь": ""})


def translit(text: str) -> str:
    return "".join(_TR.get(c, c) for c in text.lower())

use serde_json::{json, Value};

pub fn mood(value: f64) -> &'static str {
    for (limit, mood) in [
        (10, "angry"),
        (25, "annoyed"),
        (35, "hurt"),
        (45, "sad"),
        (55, "concerned"),
        (65, "tired"),
        (75, "calm"),
        (85, "thoughtful"),
        (92, "soft"),
        (97, "shy"),
        (99, "happy"),
    ] {
        if value <= f64::from(limit) {
            return mood;
        }
    }
    "excited"
}

fn action_mood(actions: &[String]) -> Option<&'static str> {
    actions.iter().rev().find_map(|a| {
        Some(
            match a
                .trim()
                .trim_matches(['[', ']'])
                .to_ascii_lowercase()
                .as_str()
            {
                "smile" | "wink" => "happy",
                "gattsu" | "jaan" => "excited",
                "kandou" => "soft",
                "sad" | "cry" => "sad",
                "angry" | "pui" => "annoyed",
                "thinking" | "nf" | "nnf" | "eeto" | "odoodo" => "thoughtful",
                "shame" => "shy",
                "surprised" | "scared" => "surprised",
                "sleep" => "tired",
                _ => return None,
            },
        )
    })
}

pub fn analyze(text: &str, actions: &[String]) -> Value {
    let has = |words: &[&str]| words.iter().any(|word| text.contains(word));
    let mut affection = 0;
    let mut trust = 0;
    let mut intensity = 24;
    let mut mood = action_mood(actions);
    let mut reasons = vec![];
    if has(&["喜欢你", "爱你", "想你", "抱抱"]) {
        affection += 5;
        trust += 2;
        mood.get_or_insert("shy");
        intensity = 70;
        reasons.push("用户表达了亲近感");
    } else if has(&[
        "谢谢",
        "感谢",
        "辛苦了",
        "可爱",
        "真好",
        "好棒",
        "厉害",
        "开心",
        "高兴",
    ]) {
        affection += 2;
        trust += 1;
        mood.get_or_insert("happy");
        intensity = 55;
        reasons.push("用户语气积极");
    }
    if has(&["谢谢", "感谢", "辛苦了", "帮大忙"]) {
        affection += 1;
        trust += 2;
        mood.get_or_insert("soft");
        intensity = intensity.max(45);
        reasons.push("用户表达感谢");
    }
    if has(&[
        "难过",
        "伤心",
        "痛苦",
        "害怕",
        "焦虑",
        "压力",
        "好累",
        "累死",
        "孤独",
        "失眠",
        "不开心",
    ]) {
        trust += 1;
        mood = Some("concerned");
        intensity = 65;
        reasons.push("用户表达了压力或低落");
    }
    if has(&[
        "讨厌你",
        "烦死你",
        "闭嘴",
        "滚",
        "笨蛋",
        "没用",
        "失望",
        "生气了",
    ]) {
        affection -= 5;
        trust -= 3;
        mood = Some("hurt");
        intensity = 70;
        reasons.push("用户语气伤人");
    }
    if has(&["对不起", "抱歉", "不好意思", "我错了"]) {
        affection += 1;
        trust += 2;
        if matches!(mood, None | Some("hurt" | "annoyed" | "angry")) {
            mood = Some("soft");
        }
        intensity = intensity.max(45);
        reasons.push("用户表达歉意");
    }
    if reasons.is_empty() {
        reasons.push("普通互动");
    }
    json!({
        "affection_delta": affection,
        "trust_delta": trust,
        "familiarity_delta": i32::from(!text.trim().is_empty()),
        "mood": mood.unwrap_or("calm"),
        "mood_intensity": intensity,
        "reason": reasons.join("；"),
        "memories": []
    })
}

#[test]
fn interaction_precedence() {
    assert_eq!(
        analyze("喜欢你", &["[WINK]".into(), "unknown".into()])["mood"],
        "happy"
    );
    let v = analyze("讨厌你，对不起", &[]);
    assert_eq!(v["mood"], "soft");
    assert_eq!(v["trust_delta"], -1);
    assert_eq!(v["affection_delta"], -4);
    assert_eq!(mood(99.), "happy");
    assert_eq!(mood(100.), "excited");
}

use std::collections::VecDeque;

#[derive(Clone, Copy, Default)]
pub struct Pose {
    pub open: f32,
    pub form: f32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Viseme {
    Open,
    Round,
    Smile,
    Pucker,
    Closed,
    Teeth,
    Neutral,
}

impl Viseme {
    fn pose(self) -> Pose {
        let (open, form) = match self {
            Self::Open => (0.55, 0.0),
            Self::Round => (0.34, -0.72),
            Self::Smile => (0.28, 0.82),
            Self::Pucker => (0.22, -1.0),
            Self::Closed => (0.0, 0.0),
            Self::Teeth => (0.18, 0.32),
            Self::Neutral => (0.24, 0.0),
        };
        Pose { open, form }
    }
}

#[derive(Default)]
pub(super) struct LipSync {
    pending: VecDeque<Viseme>,
    scheduled: Option<(Viseme, usize)>,
    units_per_second: u32,
    level: f32,
    base: Pose,
}

impl LipSync {
    pub(super) fn prepare(&mut self, text: &str, language: &str, append: bool) {
        if !append {
            self.pending.clear();
            self.scheduled = None;
        }
        let language = language.to_ascii_lowercase();
        self.units_per_second = match language.as_str() {
            "english" | "en" | "英文" => 10,
            "japanese" | "ja" | "日文" => 8,
            _ => 7,
        };
        let chinese = matches!(language.as_str(), "chinese" | "zh" | "中文");
        let mut chars = text.char_indices().peekable();
        while let Some((start, ch)) = chars.next() {
            if is_latin_word(ch) {
                while chars.next_if(|&(_, ch)| is_latin_word(ch)).is_some() {}
                let end = chars.peek().map_or(text.len(), |&(offset, _)| offset);
                self.latin(&text[start..end]);
            } else if !ch.is_whitespace() && !matches!(ch, '\u{1c}'..='\u{1f}') {
                self.pending.push_back(match ch {
                    '\u{3040}'..='\u{30ff}' => kana(ch),
                    '\u{3400}'..='\u{9fff}' if chinese => Viseme::Open,
                    ch if ",，.。!！?？:：;；、~～-".contains(ch) => Viseme::Closed,
                    _ => Viseme::Neutral,
                });
            }
        }
    }

    fn latin(&mut self, text: &str) {
        use Viseme::*;
        let lowercase = text.to_ascii_lowercase();
        let mut word = lowercase.as_bytes();
        while let Some(&ch) = word.first() {
            let pair = word.get(..2);
            let (viseme, len) = match (ch, pair) {
                (_, Some(b"mb" | b"mp")) => (Closed, 2),
                (b'm' | b'b' | b'p', _) => (Closed, 1),
                (b'f' | b'v', _) => (Teeth, 1),
                _ if word.starts_with(b"you") || word.starts_with(b"yoo") => (Pucker, 3),
                (_, Some(b"oo" | b"uu" | b"ew")) => (Pucker, 2),
                (_, Some(b"ow" | b"oh" | b"oa" | b"ou" | b"aw" | b"au")) => (Round, 2),
                (b'i' | b'y', _) | (_, Some(b"ee" | b"ea" | b"ie")) => (Smile, 1),
                (b'u', _) => (Pucker, 1),
                (b'o', _) => (Round, 1),
                (b'r' | b'l' | b'w' | b'n', _) => (Neutral, 1),
                _ => (Open, 1),
            };
            self.pending.push_back(viseme);
            word = &word[len..];
        }
    }

    pub(super) fn allocate(&mut self, frames: usize, sample_rate: u32) -> Vec<(usize, Viseme)> {
        let units = (frames as f64 / f64::from(sample_rate) * f64::from(self.units_per_second))
            .round_ties_even() as usize;
        let count = units.max(1).min(frames).min(self.pending.len());
        if count == 0 {
            return vec![(frames, Viseme::Neutral)];
        }
        let per_unit = frames / count;
        self.pending
            .drain(..count)
            .enumerate()
            .map(|(i, viseme)| {
                let end = if i + 1 == count {
                    frames
                } else {
                    (i + 1) * per_unit
                };
                (end, viseme)
            })
            .collect()
    }

    pub(super) fn allocate_stream(
        &mut self,
        frames: usize,
        sample_rate: u32,
    ) -> Vec<(usize, Viseme)> {
        let frames_per_unit = (sample_rate / self.units_per_second.max(1)).max(1) as usize;
        let mut marks = Vec::new();
        let mut end = 0;
        while end < frames {
            let Some((viseme, remaining)) = self.scheduled.take().or_else(|| {
                self.pending
                    .pop_front()
                    .map(|viseme| (viseme, frames_per_unit))
            }) else {
                marks.push((frames, Viseme::Neutral));
                break;
            };
            let take = remaining.min(frames - end);
            end += take;
            marks.push((end, viseme));
            if take < remaining {
                self.scheduled = Some((viseme, remaining - take));
            }
        }
        marks
    }

    pub(super) fn observe(&mut self, viseme: Viseme, rms: f32, peak: f32) {
        self.base = viseme.pose();
        self.level = self.level.max((rms * 4.0).max(peak * 0.35).min(0.55));
    }

    pub(super) fn tick(&mut self) -> (f32, Pose) {
        let level = self.level;
        self.level *= 0.55;
        let pose = if self.base.open < 0.05 {
            Pose {
                open: (level * 0.2).min(0.04),
                form: 0.0,
            }
        } else {
            let activity = if level > 0.01 {
                (level / 0.18).min(1.0)
            } else {
                0.0
            };
            Pose {
                open: (level * 0.9).max(self.base.open * activity).min(0.55),
                form: if activity > 0.0 {
                    self.base.form * activity.max(0.25)
                } else {
                    0.0
                },
            }
        };
        (level, pose)
    }
}

fn is_latin_word(ch: char) -> bool {
    ch.is_ascii_alphabetic() || ch == '\''
}

fn kana(ch: char) -> Viseme {
    use Viseme::*;
    if "まみむめもマミムメモばびぶべぼバビブベボぱぴぷぺぽパピプペポんン".contains(ch)
    {
        Closed
    } else if "ふフゔヴ".contains(ch) {
        Teeth
    } else if "いきぎしじちぢにひびぴみりイキギシジチヂニヒビピミリぇェゃャ".contains(ch)
    {
        Smile
    } else if "うくぐすずつづぬぶぷむゆるウクグスズツヅヌブプムユルぅゥゅュ".contains(ch)
    {
        Pucker
    } else if "おこごそぞとのほぼぽもよろをオコゴソゾトノホボポモヨロヲぉォょョ".contains(ch)
    {
        Round
    } else if "ぁァあかがさざただなはばぱやらわアカガサザタダナハバパヤラワ".contains(ch)
    {
        Open
    } else {
        Neutral
    }
}

#[cfg(test)]
mod tests {
    use super::{LipSync, Viseme::*};

    #[test]
    fn preserves_multilingual_visemes_and_resets_on_new_text() {
        let mut sync = LipSync::default();
        sync.prepare("mp you fox!", "English", false);
        assert_eq!(sync.pending, [Closed, Pucker, Teeth, Round, Open, Closed]);
        sync.prepare("まふいおあ", "Japanese", true);
        assert_eq!(
            sync.pending,
            [Closed, Pucker, Teeth, Round, Open, Closed, Closed, Teeth, Smile, Round, Open]
        );
        sync.prepare("你好。", "中文", false);
        assert_eq!(sync.pending, [Open, Open, Closed]);
    }
}

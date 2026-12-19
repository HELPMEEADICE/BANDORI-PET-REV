//! Keep the native sidebar model alive while moving between existing chats.
use super::{Conversation, ListEntry, Model};
use std::collections::HashSet;

pub(super) fn select(
    rows: &[Option<Conversation>],
    model: &impl Model<Data = ListEntry>,
    active: &Conversation,
) -> bool {
    if rows.len() != model.row_count() {
        return false;
    }
    let key = active.key();
    let Some(next) = rows.iter().position(|row| {
        row.as_ref()
            .is_some_and(|c| c.user_key == active.user_key && c.id == active.id && c.key() == key)
    }) else {
        return false;
    };
    let Some(previous) = model.iter().position(|row| row.selected) else {
        return false;
    };
    if previous == next {
        return false;
    }
    let (Some(mut old), Some(mut new)) = (model.row_data(previous), model.row_data(next)) else {
        return false;
    };
    old.selected = false;
    new.selected = true;
    model.set_row_data(previous, old);
    model.set_row_data(next, new);
    true
}

pub(super) fn ordered(
    private: Vec<Conversation>,
    groups: Vec<Conversation>,
    active: Conversation,
    pinned: impl Fn(&Conversation) -> bool,
) -> Vec<Conversation> {
    // Both queries already return most recent first, including database ID
    // tie-breaks. Replacing a preview must not change its place in that order.
    let mut seen = HashSet::new();
    let mut chats: Vec<_> = private
        .into_iter()
        .chain(groups)
        .filter(|c| seen.insert(c.key()))
        .collect();
    let key = active.key();
    if let Some(slot) = chats.iter_mut().find(|c| c.key() == key) {
        *slot = active;
    } else {
        chats.insert(0, active);
    }
    chats.sort_by_key(|c| (c.is_group(), !pinned(c)));
    chats
}

#[cfg(test)]
mod tests {
    use super::*;
    use chat_ui::slint::VecModel;

    fn chat(id: &str, names: &[&str]) -> Conversation {
        Conversation {
            id: id.into(),
            user_key: "user".into(),
            members: names.iter().map(|s| s.to_string()).collect(),
            ..Default::default()
        }
    }

    #[test]
    fn switching_between_sections_only_changes_the_two_selected_flags() {
        let a = chat("1", &["a"]);
        let b = chat("2", &["b"]);
        let group = chat("g", &["a", "b"]);
        let rows = [
            None,
            Some(a.clone()),
            Some(b.clone()),
            None,
            Some(group.clone()),
        ];
        let model = VecModel::from(
            rows.iter()
                .enumerate()
                .map(|(i, c)| ListEntry {
                    heading: c.is_none(),
                    selected: i == 1,
                    title: i.to_string().into(),
                    pinned: i == 1,
                    ..Default::default()
                })
                .collect::<Vec<_>>(),
        );
        for (target, index) in [(&group, 4), (&b, 2), (&a, 1)] {
            assert!(select(&rows, &model, target));
            for (i, item) in model.iter().enumerate() {
                assert_eq!(item.selected, i == index);
                assert_eq!(item.title.as_str(), i.to_string());
                assert_eq!(item.heading, rows[i].is_none());
                assert_eq!(item.pinned, i == 1);
            }
        }
        assert!(!select(&rows, &model, &a)); // Same row needs a data refresh.
        assert!(!select(&rows, &model, &chat("3", &["b"])));
        let mut other_user = b;
        other_user.user_key = "other".into();
        assert!(!select(&rows, &model, &other_user));
        assert!(model.row_data(1).unwrap().selected);
    }

    #[test]
    fn refreshing_a_preview_retains_database_order_with_pins_and_timestamp_ties() {
        let a = chat("1", &["a"]);
        let b = chat("2", &["b"]);
        let c = chat("3", &["c"]);
        let ab = chat("4", &["a", "b"]);
        let ac = chat("5", &["a", "c"]);
        let mut active = b.clone();
        active.title = "last reply".into();
        let entries = ordered(
            vec![a, b, c, chat("0", &["a"])],
            vec![ab, ac],
            active,
            |c| c.id == "3" || c.id == "5",
        );
        assert_eq!(
            entries.iter().map(|c| c.id.as_str()).collect::<Vec<_>>(),
            ["3", "1", "2", "5", "4"]
        );
        assert_eq!(entries[2].title, "last reply");
    }
}

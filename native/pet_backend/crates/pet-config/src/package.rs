use std::collections::HashMap;

pub const SECRET_KEYS: &[&str] = &[
    "llm_api_key",
    "llm_aux_api_key",
    "asr_api_key",
    "ai_status_token",
    "chat_integration_token",
    "napcat_access_token",
];

/// Match each local credential set once, preserving local order followed by import order.
pub fn profile_merge_plan(
    current: &[String],
    incoming: &[String],
) -> (Vec<usize>, Vec<Option<usize>>) {
    let mut previous: HashMap<_, _> = current
        .iter()
        .enumerate()
        .map(|(i, name)| (name, i))
        .collect();
    let matches = incoming.iter().map(|name| previous.remove(name)).collect();
    let retained = current
        .iter()
        .filter_map(|name| previous.remove(name))
        .collect();
    (retained, matches)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn credentials_are_consumed_once() {
        let names = ["A", "B", "C"].map(String::from);
        let incoming = ["B", "B", "D"].map(String::from);
        assert_eq!(
            profile_merge_plan(&names, &incoming),
            (vec![0, 2], vec![Some(1), None, None])
        );
    }
}

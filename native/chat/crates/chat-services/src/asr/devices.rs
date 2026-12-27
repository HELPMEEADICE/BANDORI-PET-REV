//! Use the same Vulkan inventory as the recognizer. Adapter indices can change
//! between the settings process and chat, so never store one as a preference.
use crate::Result;
use serde::Serialize;
use serde_json::{json, Value};

#[derive(Serialize)]
pub(super) struct Gpu {
    id: String,
    pub name: String,
    #[serde(skip)]
    pub model: String,
    #[serde(skip)]
    pub index: usize,
}

fn inventory() -> Result<Vec<Gpu>> {
    let adapters = sensevkoice::list_devices().map_err(|e| format!("Vulkan：{e:#}"))?;
    let mut devices = Vec::new();
    for adapter in adapters {
        add_gpu(
            &mut devices,
            adapter.index,
            adapter.vendor_id,
            adapter.device_id,
            &adapter.pci_bus,
            adapter.name,
        );
    }
    Ok(devices)
}

fn add_gpu(
    devices: &mut Vec<Gpu>,
    index: usize,
    vendor: u32,
    product: u32,
    bus: &str,
    model: String,
) {
    let base = format!("vulkan:{vendor:04x}:{product:04x}:{bus}");
    // Some drivers expose no PCI address. Distinguish otherwise identical
    // cards by their order among matching devices, independent of other GPUs.
    let mut id = base.clone();
    let mut ordinal = 1;
    while devices.iter().any(|d| d.id == id) {
        ordinal += 1;
        id = format!("{base}#{ordinal}");
    }
    let mut name = model.clone();
    for other in devices.iter_mut().filter(|d| d.model == model) {
        other.name = format!("{} (GPU {})", other.model, other.index);
        name = format!("{model} (GPU {index})");
    }
    devices.push(Gpu {
        id,
        name,
        model,
        index,
    });
}

pub fn asr_devices() -> Result<Value> {
    Ok(json!({"devices":inventory()?}))
}

pub(super) fn resolve(selection: &str) -> Result<Option<Gpu>> {
    match selection {
        "auto" | "cpu" => Ok(None),
        id if id.starts_with("vulkan:") => find_gpu(inventory()?, id).map(Some),
        _ => Err("推理设备设置无效，请在语音识别设置中重新选择".into()),
    }
}

fn find_gpu(devices: Vec<Gpu>, id: &str) -> Result<Gpu> {
    devices
        .into_iter()
        .find(|d| d.id == id)
        .ok_or_else(|| "所选显卡不可用，请在语音识别设置中刷新列表或选择其他设备".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preferences_match_the_same_card_after_an_index_change() {
        let mut original = vec![];
        add_gpu(&mut original, 0, 0x10de, 27, "0000:01:00.0", "GPU A".into());
        let selection = original.remove(0).id;
        let mut reordered = vec![];
        add_gpu(
            &mut reordered,
            0,
            0x8086,
            12,
            "0000:00:02.0",
            "GPU B".into(),
        );
        add_gpu(
            &mut reordered,
            1,
            0x10de,
            27,
            "0000:01:00.0",
            "GPU A".into(),
        );
        assert_eq!(find_gpu(reordered, &selection).unwrap().index, 1);
        assert!(find_gpu(vec![], &selection).is_err());
    }

    #[test]
    fn identical_cards_get_distinct_labels_and_keys_even_when_pci_is_missing() {
        for second in ["0000:02:00.0", ""] {
            let mut devices = vec![];
            for (i, bus) in ["", second].into_iter().enumerate() {
                add_gpu(&mut devices, i, 1, 2, bus, "Same GPU".into());
            }
            assert_ne!(devices[0].name, devices[1].name);
            assert_ne!(devices[0].id, devices[1].id);
            let wire = json!(devices);
            assert_eq!(
                wire[1],
                json!({"name": devices[1].name, "id":devices[1].id})
            );
        }
    }

    #[test]
    fn unknown_preferences_cannot_enable_a_different_adapter() {
        assert!(resolve("auto").unwrap().is_none());
        assert!(resolve("cpu").unwrap().is_none());
        assert!(resolve("0").is_err());
        assert!(resolve("NVIDIA").is_err());
    }
}

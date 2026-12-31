"""Settings-side normalization. Runtime vision tests live in pet-services/src/outfit/tests.rs."""

import unittest

from bandori_models.outfit_description_config import normalize_outfit_descriptions, outfit_description_key


class OutfitDescriptionTest(unittest.TestCase):
    def test_normalization_rejects_incomplete_entries(self):
        valid_key = outfit_description_key("kasumi", "casual")
        normalized = normalize_outfit_descriptions({
            valid_key: {
                "character": "kasumi",
                "costume": "casual",
                "description": "白色上衣搭配红色短裙。",
            },
            "broken": {"description": "missing identity"},
        })

        self.assertEqual([valid_key], list(normalized))

    def test_legacy_names_are_canonicalized_and_visual_data_is_bounded(self):
        source = {
            "legacy": {
                "character": " one ",
                "costume": " dress ",
                "description": "服装描述：  " + "简" * 1280,
                "costume_name": "饰" * 256,
                "generated_by": "x" * 22,
            }
        }
        normalized = normalize_outfit_descriptions(source)
        self.assertEqual(list(normalized), ["one\tdress"])
        row = normalized["one\tdress"]
        self.assertEqual(row["description"], "简" * 1200)
        self.assertEqual(row["costume_name"], "饰" * 200)
        self.assertEqual(row["generated_by"], "x" * 20)


if __name__ == "__main__":
    unittest.main()

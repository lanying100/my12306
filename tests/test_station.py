import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.station import (  # noqa: E402
    city_rep_code,
    load_station_index,
    normalize_place_name,
    parse_station_text,
    resolve_place,
    split_station_suffix,
)

STATIONS = [
    ("上海", "SHH", "shanghai", "上海"),
    ("上海虹桥", "AOH", "shanghai", "上海"),
    ("上海南", "SNH", "shanghai", "上海"),
    ("松江", "SAH", "shanghai", "上海"),
    ("潢川", "HCN", "xinyang", "信阳"),
    ("信阳", "XYN", "xinyang", "信阳"),
    ("信阳东", "XVN", "xinyang", "信阳"),
    ("北京", "BJP", "beijing", "北京"),
    ("北京南", "VNP", "beijing", "北京"),
    ("北京西", "BXP", "beijing", "北京"),
    ("南京", "NJH", "nanjing", "南京"),
    ("成都东", "ICW", "chengdu", "成都"),
    ("成都南", "CNW", "chengdu", "成都"),
]


def make_js():
    parts = []
    for idx, (name, code, city_code, city) in enumerate(STATIONS, 1):
        parts.append(f"@{code.lower()}|{name}|{code}|pinyin{idx}|abbr|{idx}|{city_code}|{city}")
    return "var station_names ='" + "".join(parts) + "';"


class TestStationResolve(unittest.TestCase):
    def setUp(self):
        self.index = parse_station_text(make_js())
        self.by_city = self.index.by_city
        self.by_code = self.index.by_code

    def resolve(self, raw):
        return resolve_place(self.by_city, self.by_code, raw)

    def test_city_input_aggregates_all_stations(self):
        place = self.resolve("上海")
        self.assertEqual(place["kind"], "city")
        self.assertEqual(place["name"], "上海")
        self.assertEqual(place["query_code"], "SHH")
        self.assertEqual(place["allowed_codes"], {"SHH", "AOH", "SNH", "SAH"})
        self.assertEqual(place["station_count"], 4)

    def test_station_suffix_only_matches_station(self):
        for raw in ("上海站", "上海火车站"):
            place = self.resolve(raw)
            self.assertEqual(place["kind"], "station")
            self.assertEqual(place["name"], "上海")
            self.assertEqual(place["query_code"], "SHH")
            self.assertEqual(place["allowed_codes"], {"SHH"})

    def test_station_without_suffix(self):
        place = self.resolve("上海虹桥")
        self.assertEqual(place["kind"], "station")
        self.assertEqual(place["query_code"], "AOH")
        self.assertEqual(place["allowed_codes"], {"AOH"})

        place = self.resolve("上海虹桥站")
        self.assertEqual(place["kind"], "station")
        self.assertEqual(place["query_code"], "AOH")

    def test_huangchuan_and_xinyang(self):
        place = self.resolve("潢川")
        self.assertEqual(place["kind"], "station")
        self.assertEqual(place["name"], "潢川")
        self.assertEqual(place["city"], "信阳")
        self.assertEqual(place["query_code"], "HCN")

        place = self.resolve("潢川站")
        self.assertEqual(place["kind"], "station")
        self.assertEqual(place["query_code"], "HCN")

        place = self.resolve("信阳")
        self.assertEqual(place["kind"], "city")
        self.assertIn("HCN", place["allowed_codes"])
        self.assertIn("XYN", place["allowed_codes"])

        place = self.resolve("信阳站")
        self.assertEqual(place["kind"], "station")
        self.assertEqual(place["query_code"], "XYN")

    def test_beijing_south_station(self):
        place = self.resolve("北京南站")
        self.assertEqual(place["kind"], "station")
        self.assertEqual(place["name"], "北京南")
        self.assertEqual(place["query_code"], "VNP")

        place = self.resolve("北京")
        self.assertEqual(place["kind"], "city")
        self.assertEqual(place["allowed_codes"], {"BJP", "VNP", "BXP"})

    def test_unknown_and_empty(self):
        self.assertIsNone(self.resolve("不存在的地方"))
        self.assertIsNone(self.resolve(""))
        self.assertIsNone(self.resolve("   "))

    def test_suffix_helpers(self):
        self.assertEqual(split_station_suffix("上海火车站"), ("上海", True))
        self.assertEqual(split_station_suffix("潢川站"), ("潢川", True))
        self.assertEqual(split_station_suffix("上海"), ("上海", False))
        self.assertEqual(normalize_place_name(" 上海火车站 "), "上海")

    def test_city_rep_code(self):
        self.assertEqual(city_rep_code(self.by_city, "上海"), "SHH")
        # 没有与城市同名或前缀匹配的站时取第一个
        self.assertEqual(city_rep_code(self.by_city, "成都"), "ICW")

    def test_list_places_is_city_name_flag(self):
        places = self.index.list_places()
        self.assertIn("上海", places["cities"])
        self.assertEqual(places["cities"], sorted(places["cities"]))
        station_map = {s["name"]: s for s in places["stations"]}
        self.assertTrue(station_map["上海"]["is_city_name"])
        self.assertTrue(station_map["北京"]["is_city_name"])
        self.assertFalse(station_map["潢川"]["is_city_name"])


class TestStationStorage(unittest.TestCase):
    def test_load_from_file_write_db_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config = Config(data_dir=tmp_path, db_path=tmp_path / "test.db", station_refresh_days=7)
            db = Database(config.db_path)
            db.init()
            config.station_file.write_text(make_js(), encoding="utf-8")

            try:
                index = load_station_index(config, db, download=False)
                self.assertEqual(len(index.by_code), len(STATIONS))
                self.assertEqual(len(db.load_stations()), len(STATIONS))

                # 站点文件丢失且不能下载时，回退数据库
                config.station_file.unlink()
                fallback = load_station_index(config, db, download=False)
                self.assertEqual(len(fallback.by_code), len(STATIONS))
                place = fallback.resolve("上海站")
                self.assertEqual(place["query_code"], "SHH")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()

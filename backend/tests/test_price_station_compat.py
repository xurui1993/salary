import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fengshen_processor import XIAOXIANG_STATION_KEYWORD_MAP
from price_matching import UniqueNamePrices, match_daily_price, record_price_station, resolve_price_station


class PriceStationCompatTests(unittest.TestCase):
    def test_xiaoxiang_dian_matches_zhan_in_price_archive(self):
        site_index = {}
        record_price_station(site_index, '2026-12-10', '云梯站')
        by_idcard = {'2026-12-10_云梯站_445102199004302336': '5.30'}
        by_id = {}
        by_name = UniqueNamePrices()
        by_name.add('2026-12-10_云梯站_蔡文杰', '5.30', ('card', '445102199004302336'))

        alt = resolve_price_station('2026-12-10', '小象超市-云梯店-CZ4001', site_index, XIAOXIANG_STATION_KEYWORD_MAP)
        self.assertEqual(alt, '云梯站')

        price, strategy, card = match_daily_price(
            '2026-12-10', '小象超市-云梯店-CZ4001', '780965', '蔡文杰',
            ('445102199004302336',), by_id, by_idcard, by_name,
            alternate_station=alt, prefer_idcard=True,
        )
        self.assertEqual(price, '5.30')
        self.assertIn('身份证(关键字)', strategy)
        self.assertEqual(card, '445102199004302336')

    def test_city_prefix_and_dian_swap_matches_uniquely(self):
        site_index = {}
        record_price_station(site_index, '2026-12-10', '惠州金山湖站')
        alt = resolve_price_station('2026-12-10', '小象超市-金山湖店-HZ1005', site_index, XIAOXIANG_STATION_KEYWORD_MAP)
        self.assertEqual(alt, '惠州金山湖站')

    def test_coexisting_new_and_old_names_for_same_store_resolve_sibling(self):
        """同日价格档案同时存在「小象超市-云梯店-CZ4001」和「云梯站」时，排除自身后唯一回退到「云梯站」。"""
        site_index = {}
        record_price_station(site_index, '2026-12-10', '小象超市-云梯店-CZ4001')
        record_price_station(site_index, '2026-12-10', '云梯站')
        alt = resolve_price_station('2026-12-10', '小象超市-云梯店-CZ4001', site_index, XIAOXIANG_STATION_KEYWORD_MAP)
        self.assertEqual(alt, '云梯站')

    def test_ambiguous_same_core_stations_do_not_guess(self):
        site_index = {}
        record_price_station(site_index, '2026-12-10', '潮州云梯站')
        record_price_station(site_index, '2026-12-10', '汕头云梯站')
        # Without keyword map fallback, ambiguous core must return original station rather than guessing
        alt = resolve_price_station('2026-12-10', '云梯店', site_index, keyword_map=None)
        self.assertEqual(alt, '云梯店')

    def test_exact_match_always_takes_priority(self):
        site_index = {}
        record_price_station(site_index, '2026-12-10', '小象超市-云梯店-CZ4001')
        record_price_station(site_index, '2026-12-10', '云梯站')
        by_idcard = {
            '2026-12-10_小象超市-云梯店-CZ4001_ID1': '6.00',
            '2026-12-10_云梯站_ID1': '5.30',
        }
        price, strategy, _ = match_daily_price(
            '2026-12-10', '小象超市-云梯店-CZ4001', '1', '张三',
            ('ID1',), {}, by_idcard, UniqueNamePrices(),
            alternate_station='云梯站', prefer_idcard=True,
        )
        self.assertEqual(price, '6.00')
        self.assertEqual(strategy, '【日期 + 站点名称 + 身份证】')


if __name__ == '__main__':
    unittest.main()

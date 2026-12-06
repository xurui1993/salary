import test from 'node:test';
import assert from 'node:assert/strict';
import {
  abbreviateStationName,
  getCityStations,
  stationCountText,
} from '../src/lib/useStationDirectory';

test('abbreviateStationName extracts concise station names across platforms', () => {
  assert.equal(abbreviateStationName('小象超市-仲恺店-HZ1015'), '仲恺店');
  assert.equal(abbreviateStationName('小象超市-东步店-SZ0304'), '东步店');
  assert.equal(abbreviateStationName('深圳麻豆人-葵涌站_新专送'), '葵涌站');
  assert.equal(abbreviateStationName('茂南区-文光站'), '文光站');
  assert.equal(abbreviateStationName('深圳-山姆梅林店'), '山姆梅林店');
  assert.equal(abbreviateStationName('深圳-沃尔玛-沃尔玛香蜜湖店'), '沃尔玛香蜜湖店');
  assert.equal(abbreviateStationName('麻豆人-番禺区大学城站（高校配送）'), '番禺区大学城站');
  assert.equal(abbreviateStationName('羊角站'), '羊角站');
});

test('getCityStations and stationCountText filter by active project accurately', () => {
  const directory = {
    status: 'ready',
    cities: [
      { id: '11', name: '深圳市', station_count: 71 },
    ],
    stations: [
      { id: 'ZD00003', name: '小象超市-东步店-SZ0304', city: '深圳市', city_id: '11', project_code: 'MTXX', project_name: '小象超市' },
      { id: 'ZD00005', name: '小象超市-万丰店-SZ0318', city: '深圳市', city_id: '11', project_code: 'MTXX', project_name: '小象超市' },
      { id: 'ZD00006', name: '小象超市-康正店-SZ0170', city: '深圳市', city_id: '11', project_code: 'MTXX', project_name: '小象超市' },
      { id: 'ZD00007', name: '小象超市-桔塘店-SZ0237', city: '深圳市', city_id: '11', project_code: 'MTXX', project_name: '小象超市' },
      { id: 'ZD00008', name: '小象超市-鸿业店-SZ0263', city: '深圳市', city_id: '11', project_code: 'MTXX', project_name: '小象超市' },
      { id: 'ELE001', name: '深圳麻豆人-葵涌站_新专送', city: '深圳市', city_id: '11', project_code: 'ELE', project_name: '淘闪专送' },
    ],
  };

  const mtxxStations = getCityStations(directory, '11', { codes: ['MTXX'], names: ['小象超市'] });
  assert.equal(mtxxStations.length, 5);
  assert.equal(
    mtxxStations.map(s => s.shortName).join('，'),
    '东步店，万丰店，康正店，桔塘店，鸿业店',
  );
  assert.equal(stationCountText(directory, '11', { codes: ['MTXX'], names: ['小象超市'] }), '5站');
  assert.equal(stationCountText(directory, '11', { codes: ['ELE'], names: ['淘闪专送'] }), '1站');
  assert.equal(stationCountText(directory, '11'), '71站');
});

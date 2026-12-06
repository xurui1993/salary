import React from 'react';
import {stationCountText,type StationDirectory} from '../lib/useStationDirectory';
export function CityStationCount({
  directory,
  city,
  projectFilter,
}: {
  directory: StationDirectory | null;
  city: string;
  projectFilter?: { codes?: string[]; names?: string[] };
}) {
  const text = stationCountText(directory, city, projectFilter);
  if (!text || text === '待同步') return null;
  return <small className="wb-city-station-count">{text}</small>;
}

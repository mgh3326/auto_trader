import type { SectorStrengthResponse } from "../types/sectorStrength";

export async function fetchSectorStrength(): Promise<SectorStrengthResponse> {
  const response = await fetch("/invest/api/sector-strength", { credentials: "include" });
  if (!response.ok) throw new Error(`sector-strength ${response.status}`);
  return response.json();
}

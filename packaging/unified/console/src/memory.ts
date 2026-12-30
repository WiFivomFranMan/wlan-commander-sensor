export type MemoryReading = {MemTotal?: number; MemAvailable?: number};
export type MemoryAssessment = {total?: number; available?: number; used?: number; smallDevice: boolean; state: 'unknown' | 'normal' | 'low' | 'critical'};
const MiB = 2 ** 20;
export function assessMemory(reading?: MemoryReading | null): MemoryAssessment {
  const total = typeof reading?.MemTotal === 'number' && Number.isFinite(reading.MemTotal) && reading.MemTotal > 0 ? reading.MemTotal : undefined;
  const available = total !== undefined && typeof reading?.MemAvailable === 'number' && Number.isFinite(reading.MemAvailable) && reading.MemAvailable >= 0 && reading.MemAvailable <= total ? reading.MemAvailable : undefined;
  // Linux reserves some RAM: a 2 GB board reports less than 2 GiB in MemTotal.
  const smallDevice = total !== undefined && total < 1.5 * 2 ** 30;
  const state = available === undefined ? 'unknown' : available < 64 * MiB || available / total! < .05 ? 'critical' : available < 128 * MiB || available / total! < .15 ? 'low' : 'normal';
  return {total, available, used: available === undefined ? undefined : total! - available, smallDevice, state};
}

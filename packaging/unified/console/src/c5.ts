export const c5Channels = { '24': Array.from({length: 11}, (_, i) => i + 1), '5': [36, 40, 44, 48, 149, 153, 157, 161, 165] };
export function rfBudget(mode: string, duration: number, band: string, speed: string, on: number, off: number, count: number) {
  return mode === 'single' ? duration : mode === 'traverse' ? (band === '24' ? 11 : 9) * (speed === 'fast' ? 5000 : 30000) : on * count + off * Math.max(0, count - 1);
}
export function relativeSpectrum(units: string) {return units === 'relative' || units === 'relative_encoded_fft';}

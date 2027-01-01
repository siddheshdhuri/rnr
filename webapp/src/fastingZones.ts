export const fastingZones = [
  { start: 0, end: 4, label: "Fed state", icon: "utensils", color: "#ca7819" },
  { start: 4, end: 8, label: "Post-absorptive", icon: "hourglass", color: "#cd725f" },
  { start: 8, end: 12, label: "Early fat burning", icon: "flame", color: "#168a80" },
  { start: 12, end: 16, label: "Peak fat burning", icon: "bolt", color: "#16865e" },
  { start: 16, end: 20, label: "Early ketosis", icon: "brain", color: "#2985bd" },
  { start: 20, end: 24, label: "Established ketosis", icon: "molecule", color: "#5473d2" },
  { start: 24, end: 36, label: "Deep ketosis & autophagy", icon: "recycle", color: "#9069c9" },
] as const;

export function fastingZone(elapsedSeconds: number) {
  if (!Number.isFinite(elapsedSeconds) || elapsedSeconds < 0) return undefined;
  return fastingZones.find((zone) => elapsedSeconds < zone.end * 3600);
}

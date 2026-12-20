// D-572 (F5): per-feature SVG icons rendered above the waveform bars of a feature group.
// Each icon draws ONLY the named object on a transparent background inside a 100x100 box,
// contours in anthracite, fills matching the object. Rendered via <FeatureIcon flag x y size/>.
import { memo, type JSX } from "react";
import type { FeatureFlag } from "../lib/featureFlags";
import { catalogIcon } from "../lib/featureCatalog"; // PLG-ANF-011: plugin-contributed SVG icons

const CONTOUR = "#262626"; // anthracite contours (D-572)

// circular saw blade with coarse teeth (zaag) - D-583: the teeth are angled like on a
// real circular saw blade: every tooth is a trapezoid/hook whose leading (cutting) edge
// slants from the blade rim up to a short flat tip, instead of a plain radial triangle
function SawBlade() {
  const teeth: string[] = [];
  const cx = 50;
  const cy = 50;
  const n = 12;
  const r0 = 34;
  const r1 = 46;
  for (let i = 0; i < n; i++) {
    const da = (2 * Math.PI) / n;
    const a0 = i * da; // base front (rim)
    const a1 = a0 + 0.55 * da; // tip front - slanted cutting edge between a0 and a1
    const a2 = a0 + 0.85 * da; // tip back - short flat tip between a1 and a2
    const a3 = a0 + da; // base back (rim)
    const p = (r: number, a: number) => `${cx + r * Math.cos(a)} ${cy + r * Math.sin(a)}`;
    teeth.push(`M${p(r0, a0)}L${p(r1, a1)}L${p(r1, a2)}L${p(r0, a3)}Z`);
  }
  return (
    <g>
      <path d={teeth.join(" ")} fill="#b91c1c" stroke={CONTOUR} strokeWidth="2" strokeLinejoin="round" />
      <circle cx={cx} cy={cy} r="34" fill="#d4d4d4" stroke={CONTOUR} strokeWidth="2.5" />
      <circle cx={cx} cy={cy} r="8" fill="#f5f5f5" stroke={CONTOUR} strokeWidth="2" />
    </g>
  );
}

// electric guitar (metal_wall)
function EGuitar() {
  return (
    <g stroke={CONTOUR} strokeWidth="2.5" strokeLinejoin="round" strokeLinecap="round">
      {/* neck + headstock */}
      <rect x="46" y="6" width="8" height="46" fill="#a16207" />
      <rect x="42" y="2" width="16" height="10" rx="2" fill="#78350f" />
      {/* body */}
      <path d="M50 46 C30 46 24 58 26 68 C28 80 40 92 50 92 C60 92 72 80 74 68 C76 58 70 46 50 46 Z" fill="#c2410c" />
      <circle cx="50" cy="68" r="7" fill="#1c1917" />
      <rect x="47" y="78" width="6" height="10" fill="#1c1917" />
    </g>
  );
}

// handsaw / Fuchsschwanz with coarse teeth (triplet_kick)
function Handsaw() {
  const teeth: string[] = [];
  const n = 8;
  for (let i = 0; i < n; i++) {
    const x0 = 12 + i * 9;
    teeth.push(`M${x0} 62 L${x0 + 4.5} 72 L${x0 + 9} 62 Z`);
  }
  return (
    <g stroke={CONTOUR} strokeWidth="2.5" strokeLinejoin="round" strokeLinecap="round">
      {/* blade */}
      <path d="M12 62 L84 62 L78 40 L20 40 Z" fill="#d4d4d4" />
      <path d={teeth.join(" ")} fill="#d4d4d4" />
      {/* handle */}
      <path d="M78 40 L92 34 L92 66 L78 62 Z" fill="#b45309" />
      <path d="M82 44 L88 41 L88 58 L82 57 Z" fill="#f5f5f5" strokeWidth="1.5" />
    </g>
  );
}

// single motor cylinder (reverse_bass)
function MotorCylinder() {
  return (
    <g stroke={CONTOUR} strokeWidth="2.5" strokeLinejoin="round" strokeLinecap="round">
      {/* cooling fins */}
      <rect x="22" y="38" width="44" height="34" rx="4" fill="#60a5fa" />
      {[46, 54, 62].map((y) => (
        <line key={y} x1="24" y1={y} x2="64" y2={y} strokeWidth="1.5" />
      ))}
      {/* head */}
      <rect x="28" y="26" width="32" height="12" rx="3" fill="#93c5fd" />
      {/* piston rod */}
      <rect x="44" y="10" width="8" height="16" fill="#d4d4d4" />
      <circle cx="48" cy="10" r="5" fill="#e5e5e5" />
    </g>
  );
}

// fallback icon for flags without a core icon and without a plugin-provided SVG
function FallbackIcon() {
  return (
    <g stroke={CONTOUR} strokeWidth="2.5" strokeLinejoin="round">
      <rect x="26" y="26" width="48" height="48" rx="6" fill="#d4d4d4" />
      <circle cx="50" cy="50" r="9" fill="#f5f5f5" />
    </g>
  );
}

const ICONS: Record<FeatureFlag, () => JSX.Element> = {
  zaag: SawBlade,
  metal_wall: EGuitar,
  triplet_kick: Handsaw,
  reverse_bass: MotorCylinder,
};

// one icon, square, centered at (x + size/2, y + size/2); the caller places y so the center is y = 50
export const FeatureIcon = memo(function FeatureIcon({
  flag,
  x,
  y,
  size,
  testId,
}: {
  flag: string; // PLG-ANF-011: core or plugin-contributed flag name
  x: number;
  y: number;
  size: number;
  testId?: string;
}) {
  // PLG-ANF-011 (MOD-F3): plugin-provided SVG (server-side sanitized) wins, then the
  // core icon, then a generic fallback for unknown flags
  const pluginSvg = catalogIcon(flag);
  if (pluginSvg) {
    return (
      <g data-testid={testId} transform={`translate(${x} ${y}) scale(${size / 100})`}>
        <rect x="0" y="0" width="100" height="100" fill="transparent" />
        <g dangerouslySetInnerHTML={{ __html: pluginSvg }} />
      </g>
    );
  }
  const Icon = (ICONS as Record<string, () => JSX.Element>)[flag] ?? FallbackIcon;
  return (
    <g data-testid={testId} transform={`translate(${x} ${y}) scale(${size / 100})`}>
      <rect x="0" y="0" width="100" height="100" fill="transparent" />
      <Icon />
    </g>
  );
});

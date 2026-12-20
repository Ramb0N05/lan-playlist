// D-572 (F5): per-feature SVG icons rendered above the waveform bars of a feature group.
// PLG-ANF-013: every icon comes from the plugin catalog (GET /api/features, server-side
// sanitized SVG strings of the builtin detector plugins); flags without a catalog icon
// get the generic fallback. Rendered via <FeatureIcon flag x y size/>.
import { memo } from "react";
import { catalogIcon } from "../lib/featureCatalog";

const CONTOUR = "#262626"; // anthracite contours (D-572)

// fallback icon for flags without a plugin-provided SVG
function FallbackIcon() {
  return (
    <g stroke={CONTOUR} strokeWidth="2.5" strokeLinejoin="round">
      <rect x="26" y="26" width="48" height="48" rx="6" fill="#d4d4d4" />
      <circle cx="50" cy="50" r="9" fill="#f5f5f5" />
    </g>
  );
}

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
  // PLG-ANF-011/013 (MOD-F3): the plugin-provided SVG (server-side sanitized) wins;
  // flags without a catalog icon get the generic fallback
  const pluginSvg = catalogIcon(flag);
  if (pluginSvg) {
    return (
      <g data-testid={testId} transform={`translate(${x} ${y}) scale(${size / 100})`}>
        <rect x="0" y="0" width="100" height="100" fill="transparent" />
        <g dangerouslySetInnerHTML={{ __html: pluginSvg }} />
      </g>
    );
  }
  return (
    <g data-testid={testId} transform={`translate(${x} ${y}) scale(${size / 100})`}>
      <rect x="0" y="0" width="100" height="100" fill="transparent" />
      <FallbackIcon />
    </g>
  );
});

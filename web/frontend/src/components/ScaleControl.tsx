import {
  densityLabels,
  fontSizeLabels,
  setDensity,
  setFontSize,
  useAppearance,
  type Density,
  type FontSize,
} from "../store/appearance";
import { KemoIcon } from "./KemoIcon";
import { SelectionPill } from "./SelectionPill";
import styles from "./ScaleControl.module.css";

const FONT_SIZES: FontSize[] = ["small", "medium", "large"];
const DENSITIES: Density[] = ["comfortable", "compact", "dense"];

export function ScaleControl({
  size = "compact",
}: {
  size?: "compact" | "comfortable";
}) {
  const { fontSize, density } = useAppearance();

  return (
    <div className={`${styles.root} ${size === "comfortable" ? styles.comfortable : ""}`}>
      <div className={styles.row}>
        <div className={styles.head}>
          <KemoIcon name="scale" size={14} />
          <span>界面字号</span>
        </div>
        <div className={`${styles.track} pill-host`} role="radiogroup" aria-label="界面字号">
          <SelectionPill value={fontSize} elastic selector="button[aria-checked='true']" />
          {FONT_SIZES.map((value) => (
            <button
              key={value}
              type="button"
              role="radio"
              aria-checked={fontSize === value}
              className={`${styles.option}${fontSize === value ? ` ${styles.active}` : ""}`}
              onClick={() => setFontSize(value)}
            >
              {fontSizeLabels[value]}
            </button>
          ))}
        </div>
      </div>

      <div className={styles.row} data-matrix-host="">
        <div className={styles.head}>
          <KemoIcon name="dotMatrix" size={14} />
          <span>界面密度</span>
        </div>
        <div className={`${styles.track} pill-host`} role="radiogroup" aria-label="界面密度">
          <SelectionPill value={density} elastic selector="button[aria-checked='true']" />
          {DENSITIES.map((value) => (
            <button
              key={value}
              type="button"
              role="radio"
              aria-checked={density === value}
              className={`${styles.option}${density === value ? ` ${styles.active}` : ""}`}
              onClick={() => setDensity(value)}
            >
              {densityLabels[value]}
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

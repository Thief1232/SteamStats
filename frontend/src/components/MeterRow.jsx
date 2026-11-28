import Meter from './Meter';
import './MeterRow.css';

// Every row of one list must be given the same meterWidth / valueWidth / asideWidth (and
// either all or none of them a rank / aside): the columns have fixed widths, so the bars and
// numbers line up from row to row instead of following each row's own text length.
//   valueWidth, asideWidth — column widths in characters (monospace), text is right-aligned.
//   aside — an optional second narrow column after the value; '' leaves it empty.
export default function MeterRow({ rank, name, ratio, value, aside, meterWidth = 20, valueWidth = 9, asideWidth = 6 }) {
  const hasAside = aside !== undefined;
  const classes = ['meterrow', rank != null && 'has-rank', hasAside && 'has-aside'].filter(Boolean).join(' ');
  return (
    <div
      className={classes}
      style={{ '--meter-chars': meterWidth, '--value-chars': valueWidth, '--aside-chars': asideWidth }}
    >
      {rank != null && <span className="meterrow-rank faint">{String(rank).padStart(2, '0')}</span>}
      <span className="meterrow-name" title={name}>
        {name}
      </span>
      <span className="meterrow-meter">
        <Meter ratio={ratio} width={meterWidth} />
      </span>
      <span className="meterrow-value mono-num dim">{value}</span>
      {hasAside && <span className="meterrow-aside mono-num dim">{aside}</span>}
    </div>
  );
}

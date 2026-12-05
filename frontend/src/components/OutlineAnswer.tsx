import type { PlanOutline } from "../api";

export function OutlineAnswer({ outline }: { outline: PlanOutline }) {
  return <section className="itinerary-answer" aria-label={outline.candidate_only ? "游玩备选" : "概略游玩安排"}>
    <header><h2>{outline.title}</h2></header>
    <p>{outline.summary}</p>
    {outline.days.map((day, dayIndex) => <section className="itinerary-day" key={dayIndex}>
      {outline.days.length > 1 && <h3>第 {dayIndex + 1} 天</h3>}
      {day.stops.map((stop, index) => <article className="outline-stop" key={`${stop.poi_id}:${index}`}>
        <h3>{outline.candidate_only ? (stop.kind === "meal" ? "用餐备选" : "游玩备选") : `第 ${index + 1} 站`} · {stop.name} <small>[{stop.label}]</small></h3>
        {!outline.candidate_only && <p>{stop.duration_minutes !== null && `建议停留约 ${stop.duration_minutes} 分钟 · `}{stop.reason}</p>}
        {stop.activities.map((activity, item) => <p key={item}>{activity.text}</p>)}
      </article>)}
    </section>)}
    <div className="itinerary-notes">{outline.warnings.map((warning) => <p key={warning}>{warning}</p>)}</div>
  </section>;
}

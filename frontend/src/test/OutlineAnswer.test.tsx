import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { OutlineAnswer } from "../components/OutlineAnswer";
import type { PlanOutline } from "../api";

const outline: PlanOutline = {
  title: "万达一日安排", summary: "逛街、午餐，再去附近散步。", candidate_only: false,
  warnings: ["具体到达时间与交通尚未计算。"],
  days: [{ stops: [{ poi_id: "mall", label: "M1", name: "万达广场", kind: "visit",
    duration_minutes: 90, reason: "轻松逛街", activities: [{ text: "按兴趣挑选店铺。", evidence_ids: [] }],
    practical_info: [],
  }] }],
};

describe("outline delivery", () => {
  it("shows suggestions without pretending to have exact arrival times", () => {
    render(<OutlineAnswer outline={outline} />);
    expect(screen.getByRole("region", { name: "概略游玩安排" })).toBeInTheDocument();
    expect(screen.getByText(/第 1 站/)).toHaveTextContent("万达广场");
    expect(screen.getByText(/建议停留约 90 分钟/)).toBeInTheDocument();
    expect(screen.getByText("具体到达时间与交通尚未计算。")).toBeInTheDocument();
  });
  it("does not render invented duration or a sequential route for partial candidates", () => {
    render(<OutlineAnswer outline={{ ...outline, candidate_only: true }} />);
    expect(screen.getByRole("region", { name: "游玩备选" })).toBeInTheDocument();
    expect(screen.queryByText(/分钟/)).not.toBeInTheDocument();
    expect(screen.queryByText(/第 1 站/)).not.toBeInTheDocument();
  });
});

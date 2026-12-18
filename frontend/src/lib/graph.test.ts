import { describe, expect, it } from "vitest";
import {
  CENTRE_COLOUR,
  SIGMA_THRESHOLD,
  centreTransform,
  chooseRenderer,
  drawableEdges,
  edgeColour,
  edgeSize,
  lighten,
  nodeColour,
  sigmaNodeSize,
  clampScale,
  fitTransform,
  isDimmed,
  isUnchecked,
  isVisible,
  isolates,
  movedBeyondThreshold,
  neighboursOf,
  radiusFor,
  screenRadius,
  screenToGraph,
  labelThreshold,
  shouldAnimate,
  type MapEdge,
  type MapNode,
} from "./graph";
import { coloursForTypes, OVERFLOW_COLOUR } from "./palette";

const node = (id: string, degree = 0, type = "Company"): MapNode => ({
  entity_id: id,
  canonical_name: `Page ${id}`,
  type_id: type,
  status: "unconfirmed",
  degree,
});

// A -- B -- C, and D joined to nothing.
const EDGES = [
  { from_entity_id: "A", to_entity_id: "B", n_confirmed: 0 },
  { from_entity_id: "B", to_entity_id: "C", n_confirmed: 2 },
] as unknown as MapEdge[];

describe("what the store said", () => {
  it("calls a relation unchecked only when no source confirmed it", () => {
    expect(isUnchecked(EDGES[0])).toBe(true);
    expect(isUnchecked(EDGES[1])).toBe(false);
  });

  it("counts a page joined to nothing as an isolate", () => {
    const nodes = [node("A", 1), node("B", 2), node("D", 0)];
    expect(isolates(nodes).map((n) => n.entity_id)).toEqual(["D"]);
  });

  it("reads neighbours in either direction and never itself", () => {
    expect([...neighboursOf("B", EDGES)].sort()).toEqual(["A", "C"]);
    expect(neighboursOf("A", EDGES).has("A")).toBe(false);
  });
});

describe("what is drawn", () => {
  it("dims nothing until something is selected", () => {
    expect(isDimmed("A", null, new Set())).toBe(false);
  });

  it("dims everything but the selection and its neighbours", () => {
    const near = neighboursOf("B", EDGES);
    expect(isDimmed("B", "B", near)).toBe(false);
    expect(isDimmed("A", "B", near)).toBe(false);
    expect(isDimmed("D", "B", near)).toBe(true);
  });

  it("dims nothing when the selection has no neighbours to pick out", () => {
    expect(isDimmed("A", "D", new Set())).toBe(false);
    expect(isDimmed("D", "D", new Set())).toBe(false);
  });

  it("hides a type the legend switched off", () => {
    expect(isVisible(node("A", 1), new Set(["Company"]), false)).toBe(false);
    expect(isVisible(node("A", 1), new Set(["Person"]), false)).toBe(true);
  });

  it("hides isolates only when asked, and never a joined page", () => {
    expect(isVisible(node("D", 0), new Set(), true)).toBe(false);
    expect(isVisible(node("D", 0), new Set(), false)).toBe(true);
    expect(isVisible(node("A", 1), new Set(), true)).toBe(true);
  });

  it("keeps an unjoined page big enough to hit, and caps a hub", () => {
    expect(radiusFor(0)).toBe(5);
    expect(radiusFor(100)).toBe(18);
    expect(radiusFor(2)).toBeGreaterThan(radiusFor(1));
  });
});

describe("node size against zoom", () => {
  it("is full size at or above 1:1", () => {
    expect(screenRadius(0, 1)).toBe(5);
    expect(screenRadius(0, 3)).toBe(5);
  });

  it("shrinks when the view is zoomed out to hold a whole corpus", () => {
    expect(screenRadius(0, 0.6)).toBeLessThan(screenRadius(0, 1));
  });

  it("never shrinks past the floor, however far out the fit goes", () => {
    expect(screenRadius(0, 0.01)).toBe(screenRadius(0, 0.45));
    expect(screenRadius(0, 0.01)).toBeGreaterThan(2);
  });

  it("keeps a hub bigger than a page joined to nothing at every zoom", () => {
    for (const k of [0.2, 0.5, 1, 2]) {
      expect(screenRadius(9, k)).toBeGreaterThan(screenRadius(0, k));
    }
  });
});

describe("the view", () => {
  it("clamps zoom to the allowed range", () => {
    expect(clampScale(99)).toBe(4);
    expect(clampScale(0.001)).toBe(0.2);
    expect(clampScale(1.5)).toBe(1.5);
  });

  it("treats a small movement as a click and a large one as a drag", () => {
    expect(movedBeyondThreshold(1, 1)).toBe(false);
    expect(movedBeyondThreshold(30, 0)).toBe(true);
  });

  it("inverts the transform it was drawn with", () => {
    const t = { k: 2, x: 100, y: 50 };
    expect(screenToGraph(300, 150, t)).toEqual({ x: 100, y: 50 });
  });

  it("fits every point inside the box", () => {
    const points = [
      { x: 0, y: 0 },
      { x: 1000, y: 600 },
      { x: 500, y: 300 },
    ];
    const t = fitTransform(points, 800, 500);
    for (const p of points) {
      const sx = p.x * t.k + t.x;
      const sy = p.y * t.k + t.y;
      expect(sx).toBeGreaterThanOrEqual(0);
      expect(sx).toBeLessThanOrEqual(800);
      expect(sy).toBeGreaterThanOrEqual(0);
      expect(sy).toBeLessThanOrEqual(500);
    }
  });

  it("does not blow a tiny ego view up to fill the screen", () => {
    const t = fitTransform([{ x: 0, y: 0 }, { x: 10, y: 10 }], 800, 500);
    expect(t.k).toBeLessThanOrEqual(2.2);
  });

  it("survives an empty graph rather than returning NaN", () => {
    expect(fitTransform([], 800, 500)).toEqual({ k: 1, x: 0, y: 0 });
  });

  it("settles synchronously when motion is reduced or frames are absent", () => {
    expect(shouldAnimate(true, false)).toBe(true);
    expect(shouldAnimate(true, true)).toBe(false);
    expect(shouldAnimate(false, false)).toBe(false);
  });
});

describe("labels", () => {
  it("labels everything worth labelling in a small graph", () => {
    expect(labelThreshold([5, 4, 3, 2, 1, 0])).toBe(2);
  });

  it("raises the bar rather than overlapping in a crowded one", () => {
    const many = Array.from({ length: 200 }, (_, i) => (i % 9) + 2);
    const cut = labelThreshold(many, 24);
    expect(cut).toBeGreaterThan(2);
    expect(many.filter((d) => d >= cut).length).toBeGreaterThanOrEqual(24);
  });

  it("keeps a whole tie rather than cutting through it", () => {
    // 30 nodes all at degree 4: either all are labelled or the cut is
    // arbitrary. Keeping them is the honest option -- it never hides one node
    // while showing its equal.
    const tied = Array(30).fill(4);
    expect(tied.filter((d) => d >= labelThreshold(tied, 24)).length).toBe(30);
  });

  it("never labels a node joined to nothing", () => {
    expect(labelThreshold([0, 0, 0, 0])).toBe(2);
  });
});

describe("colour", () => {
  it("gives a type the same hue however many types are in view", () => {
    const whole = coloursForTypes(["Person", "Company", "Clause"]);
    const narrowed = coloursForTypes(["Person", "Company", "Clause"]);
    expect(narrowed.get("Person")).toBe(whole.get("Person"));
  });

  it("assigns by sorted position, not by order of appearance", () => {
    const a = coloursForTypes(["Person", "Company"]);
    const b = coloursForTypes(["Company", "Person"]);
    expect(a.get("Company")).toBe(b.get("Company"));
  });

  it("puts everything past the distinct hues in one grey bucket", () => {
    const many = coloursForTypes("abcdefghij".split(""));
    expect(many.get("h")).toBe(OVERFLOW_COLOUR);
    expect(many.get("a")).not.toBe(OVERFLOW_COLOUR);
  });
});

describe("centreTransform", () => {
  it("puts the point in the middle of the frame", () => {
    const t = centreTransform({ x: 100, y: 50 }, { k: 1 }, 800, 560);
    expect(100 * t.k + t.x).toBe(400);
    expect(50 * t.k + t.y).toBe(280);
  });
  it("comes in to the floor but never zooms out", () => {
    expect(centreTransform({ x: 0, y: 0 }, { k: 0.4 }, 800, 560).k).toBe(1);
    expect(centreTransform({ x: 0, y: 0 }, { k: 2.5 }, 800, 560).k).toBe(2.5);
  });
});

describe("renderer choice", () => {
  it("keeps the SVG renderer for a graph it can draw well", () => {
    expect(chooseRenderer(40)).toBe("svg");
    expect(chooseRenderer(SIGMA_THRESHOLD)).toBe("svg");
  });
  it("switches to WebGL once the DOM would be the bottleneck", () => {
    expect(chooseRenderer(SIGMA_THRESHOLD + 1)).toBe("sigma");
  });
  it("lets an explicit request win either way", () => {
    expect(chooseRenderer(10, "sigma")).toBe("sigma");
    expect(chooseRenderer(50000, "svg")).toBe("svg");
  });
  it("ignores a value it does not know", () => {
    expect(chooseRenderer(10, "canvas")).toBe("svg");
    expect(chooseRenderer(5000, "")).toBe("sigma");
    expect(chooseRenderer(5000, null)).toBe("sigma");
  });
});

describe("WebGL appearance", () => {
  it("lightens toward white and tolerates what is not a colour", () => {
    expect(lighten("#000000", 1)).toBe("#ffffff");
    expect(lighten("#000000", 0)).toBe("#000000");
    expect(lighten("#0072B2", 0.5)).toBe("#80b9d9");
    expect(lighten("not a colour", 0.5)).toBe("not a colour");
    expect(lighten("#000000", 9)).toBe("#ffffff");
  });
  it("washes out a page nobody has confirmed and leaves a confirmed one", () => {
    expect(nodeColour("#0072B2", "confirmed")).toBe("#0072B2");
    expect(nodeColour("#0072B2", "unconfirmed")).not.toBe("#0072B2");
    expect(nodeColour("#0072B2", "proposed")).toBe(nodeColour("#0072B2", "unconfirmed"));
  });
  it("sizes by relations, floored and capped, with the centre largest", () => {
    expect(sigmaNodeSize(0)).toBeGreaterThan(2);
    expect(sigmaNodeSize(4)).toBeGreaterThan(sigmaNodeSize(1));
    expect(sigmaNodeSize(10_000)).toBe(16);
    expect(sigmaNodeSize(0, true)).toBeGreaterThan(sigmaNodeSize(0));
    expect(CENTRE_COLOUR).toBe("#111111");
  });
  it("draws an unchecked relation paler than a checked one", () => {
    const checked = { n_confirmed: 1, from_entity_id: "a", to_entity_id: "b" };
    const unchecked = { ...checked, n_confirmed: 0 };
    expect(edgeColour(checked, null)).not.toBe(edgeColour(unchecked, null));
  });
  it("dims an edge only when something else is selected", () => {
    const e = { n_confirmed: 1, from_entity_id: "a", to_entity_id: "b" };
    expect(edgeColour(e, "c")).not.toBe(edgeColour(e, null));
    expect(edgeColour(e, "a")).toBe(edgeColour(e, null));
    expect(edgeColour(e, "b")).toBe(edgeColour(e, null));
  });
  it("makes an edge heavier with more documents, to a limit", () => {
    expect(edgeSize({ n_documents: 5 })).toBeGreaterThan(edgeSize({ n_documents: 1 }));
    expect(edgeSize({ n_documents: 500 })).toBe(3);
  });
});

describe("drawableEdges", () => {
  const nodes = [node("a"), node("b"), node("c")];
  const edge = (from: string, to: string, docs: number, type = "t"): MapEdge => ({
    from_entity_id: from,
    to_entity_id: to,
    from_name: from,
    to_name: to,
    link_type_id: type,
    n_documents: docs,
    n_sources: docs,
    n_confirmed: 0,
    max_confidence: 1,
  });
  it("drops an edge whose end is not in the graph", () => {
    expect(drawableEdges(nodes, [edge("a", "zzz", 1)])).toEqual([]);
  });
  it("drops a relation of a page to itself", () => {
    expect(drawableEdges(nodes, [edge("a", "a", 1)])).toEqual([]);
  });
  it("keeps one edge per pair, the better evidenced, in either direction", () => {
    const got = drawableEdges(nodes, [edge("a", "b", 1, "x"), edge("b", "a", 3, "y")]);
    expect(got).toHaveLength(1);
    expect(got[0].link_type_id).toBe("y");
  });
  it("keeps distinct pairs", () => {
    expect(drawableEdges(nodes, [edge("a", "b", 1), edge("b", "c", 1)])).toHaveLength(2);
  });
});

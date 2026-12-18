/**
 * The shape `/graph/map` returns, and the pure functions over it.
 *
 * Everything here is DOM-free and d3-free so it can be pinned in a unit test.
 * The rules it encodes are Orpheus's, not the drawing's: what counts as
 * confirmed, what a page joined to nothing is, and what the reader is allowed
 * to conclude from the picture.
 */

export interface MapNode {
  entity_id: string;
  canonical_name: string;
  type_id: string;
  status: string;
  degree: number;
}

export interface MapEdge {
  from_entity_id: string;
  to_entity_id: string;
  from_name: string;
  to_name: string;
  link_type_id: string;
  n_documents: number;
  n_sources: number;
  n_confirmed: number;
  max_confidence: number;
}

export interface MapPayload {
  nodes: MapNode[];
  edges: MapEdge[];
}

/**
 * A relation nobody has checked. `n_confirmed` counts the sources whose review
 * status is confirmed or amended, so zero means every document asserting this
 * relation is still an unreviewed extraction -- which the map must not draw
 * the same as a relation a person has stood behind.
 */
export function isUnchecked(edge: Pick<MapEdge, "n_confirmed">): boolean {
  return !edge.n_confirmed;
}

/**
 * Pages joined to nothing that reached the graph. In a young corpus these are
 * most of it, and they crowd out the shape the map exists to show -- but they
 * are real pages, so hiding them is the reader's choice and the control says
 * how many it is hiding.
 */
export function isolates(nodes: MapNode[]): MapNode[] {
  return nodes.filter((n) => !n.degree);
}

/** The neighbours of one page, by id. Excludes the page itself. */
export function neighboursOf(entityId: string, edges: MapEdge[]): Set<string> {
  const out = new Set<string>();
  for (const e of edges) {
    if (e.from_entity_id === entityId) out.add(e.to_entity_id);
    if (e.to_entity_id === entityId) out.add(e.from_entity_id);
  }
  out.delete(entityId);
  return out;
}

/**
 * Is this node dimmed? Only when something is selected and this is neither it
 * nor one of its neighbours. With nothing selected nothing is dimmed: a map
 * that greys most of itself on load reads as a map of almost nothing.
 */
export function isDimmed(
  entityId: string,
  selected: string | null,
  neighbours: Set<string>,
): boolean {
  if (selected === null) return false;
  // Dimming exists to pick out a neighbourhood. A page joined to nothing has
  // none, and greying all 147 others to say so tells the reader nothing the
  // panel does not say in words -- it just hides the map.
  if (neighbours.size === 0) return false;
  if (entityId === selected) return false;
  return !neighbours.has(entityId);
}

/** Is this node drawn at all, given the type filter and the isolate toggle? */
export function isVisible(
  node: MapNode,
  hiddenTypes: Set<string>,
  hideIsolates: boolean,
): boolean {
  if (hiddenTypes.has(node.type_id)) return false;
  return !(hideIsolates && !node.degree);
}

/**
 * Node radius from the number of relations, in screen pixels.
 *
 * Floored, not proportional: a page joined to nothing is the commonest thing
 * in a young corpus and still has to be a dot somebody can hit. Capped so one
 * hub does not swallow the picture.
 */
export function radiusFor(degree: number): number {
  return Math.min(5 + degree * 1.6, 18);
}

/**
 * Node radius on screen, given how far the view is zoomed out.
 *
 * Two failures sit either side of this. Sizing in graph coordinates renders
 * 159 pages as dust the moment the fit zooms out, and blows them into blobs
 * when it zooms in. Holding a constant screen size fixes both and then cannot
 * be improved on: the fit normalises away any change to the layout, so no
 * amount of repulsion separates nodes that are 10 pixels wide in a frame that
 * has to hold all of them -- measured on the calibration corpus, three very
 * different force settings all landed within 30 of the same overlap count.
 *
 * So the size follows the zoom, but only part of the way and never below a
 * floor. Zoomed out the corpus reads as a shape; zoomed in it reads as pages.
 */
export function screenRadius(degree: number, scale: number, floor = 0.45): number {
  return radiusFor(degree) * Math.min(1, Math.max(floor, scale));
}

const K_MIN = 0.2;
const K_MAX = 4;

/** Clamp a zoom factor to what the view allows. */
export function clampScale(k: number): number {
  return Math.min(K_MAX, Math.max(K_MIN, k));
}

/**
 * A pointer that has travelled this far is dragging, so the click that follows
 * is a reposition and not a selection. Without it, nudging a node opens it.
 */
export function movedBeyondThreshold(dx: number, dy: number, threshold = 4): boolean {
  return Math.hypot(dx, dy) > threshold;
}

/** Screen pixel to graph coordinate, inverting the `<g>` transform. */
export function screenToGraph(
  px: number,
  py: number,
  transform: { k: number; x: number; y: number },
): { x: number; y: number } {
  return { x: (px - transform.x) / transform.k, y: (py - transform.y) / transform.k };
}

/**
 * The transform that fits laid-out points into a box.
 *
 * A relaxation has no idea how big the viewport is, so without this the corpus
 * settles to whatever width the repulsion wants and half of it sits outside
 * the frame -- which reads as "there is nothing over there" rather than "you
 * cannot see it". Scale is capped so a two-node ego view is not blown up to
 * fill a screen.
 */
export function fitTransform(
  points: { x: number; y: number }[],
  width: number,
  height: number,
  pad = 40,
  maxScale = 2.2,
): { k: number; x: number; y: number } {
  if (!points.length) return { k: 1, x: 0, y: 0 };
  const xs = points.map((p) => p.x);
  const ys = points.map((p) => p.y);
  const x0 = Math.min(...xs);
  const x1 = Math.max(...xs);
  const y0 = Math.min(...ys);
  const y1 = Math.max(...ys);
  const k = Math.min(
    (width - pad * 2) / Math.max(x1 - x0, 1),
    (height - pad * 2) / Math.max(y1 - y0, 1),
    maxScale,
  );
  return {
    k,
    x: pad - x0 * k + (width - pad * 2 - (x1 - x0) * k) / 2,
    y: pad - y0 * k + (height - pad * 2 - (y1 - y0) * k) / 2,
  };
}

/**
 * Should the simulation animate? Only when the platform can drive frames and
 * the viewer has not asked for less motion; otherwise the layout is settled in
 * one synchronous pass and drawn once.
 */
export function shouldAnimate(hasRaf: boolean, reduceMotion: boolean): boolean {
  return hasRaf && !reduceMotion;
}


/**
 * The degree at which a node earns a permanent label.
 *
 * A fixed threshold does not survive a change in what the corpus contains.
 * Giving contracts pages turned 57 relations into 175 and took the map from 8
 * labels to 121 -- past the point where any of them could be read, because
 * they overlapped each other. This keeps roughly `most` of them: the highest
 * degrees, whatever those are in this graph. Everything else names itself when
 * the pointer is on it or when it is selected, so nothing becomes unreachable
 * -- only quiet.
 */
export function labelThreshold(
  degrees: number[],
  most = 24,
  floor = 2,
): number {
  const ranked = degrees.filter((d) => d >= floor).sort((a, b) => b - a);
  if (ranked.length <= most) return floor;
  // The degree of the `most`-th node, so ties above it are all kept rather
  // than cut arbitrarily mid-tie.
  return ranked[most - 1];
}

/**
 * The transform that puts one point in the middle of the frame.
 *
 * Used when a search result is chosen: selecting a node that is off-screen, or
 * a speck at the fitted zoom, would leave the reader looking at a panel about
 * something they cannot see. Never zooms *out* -- the reader chose the scale --
 * but comes in to `minScale` so the node is findable.
 */
export function centreTransform(
  point: { x: number; y: number },
  current: { k: number },
  width: number,
  height: number,
  minScale = 1,
): { k: number; x: number; y: number } {
  const k = clampScale(Math.max(current.k, minScale));
  return { k, x: width / 2 - point.x * k, y: height / 2 - point.y * k };
}

/** One result from `/-/orpheus/find`. */
export interface PageHit {
  entity_id: string;
  canonical_name: string;
  type_id: string;
  status: string;
  n_mentions: number;
  match: string;
  /** The other name it was found under, when that is not its own. */
  matched: string | null;
}

// -- the WebGL renderer ------------------------------------------------------
//
// The SVG renderer draws every node as a DOM element and relaxes the layout
// with d3 on the main thread. That is right for the few hundred pages a young
// corpus has, and it stops being right somewhere in the low thousands: the DOM
// is what gives out first. Above that the same payload is drawn by Sigma on a
// WebGL canvas. These are the decisions that do not need a GPU, so they can be
// pinned in a test.

export type Renderer = "svg" | "sigma";

/** Past this many pages the SVG renderer is too slow to be the default. */
export const SIGMA_THRESHOLD = 1500;

/**
 * Which renderer draws this graph. An explicit choice wins -- the reader asked,
 * or a test did -- and anything else is decided by size. An unrecognised value
 * is ignored, so a mistyped `?renderer=` still shows a map.
 */
export function chooseRenderer(nodeCount: number, requested?: string | null): Renderer {
  if (requested === "svg" || requested === "sigma") return requested;
  return nodeCount > SIGMA_THRESHOLD ? "sigma" : "svg";
}

/** Blend `#rrggbb` toward white. 0 leaves it alone, 1 is white. */
export function lighten(hex: string, amount: number): string {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex);
  if (!m) return hex;
  const n = parseInt(m[1], 16);
  const t = Math.min(1, Math.max(0, amount));
  const mix = (c: number) => Math.round(c + (255 - c) * t);
  const out = (mix((n >> 16) & 255) << 16) | (mix((n >> 8) & 255) << 8) | mix(n & 255);
  return `#${out.toString(16).padStart(6, "0")}`;
}

/**
 * Node size on a WebGL canvas. Sigma sizes in pixels at the default zoom, and
 * with thousands of nodes the SVG renderer's floor of 5 is too big to read the
 * shape, so this starts smaller but keeps the same ordering by relations.
 */
export function sigmaNodeSize(degree: number, isCentre = false): number {
  const base = Math.min(2.5 + Math.sqrt(Math.max(degree, 0)) * 2.2, 16);
  return isCentre ? Math.max(base, 8) * 1.4 : base;
}

/**
 * Colour of a node. Pages nobody has confirmed are washed out rather than drawn
 * with a lower fill opacity, because the WebGL programs do not blend a node over
 * its edges the way an SVG fill does; the reader still sees "faded = unchecked".
 */
export function nodeColour(base: string, status: string): string {
  return status === "confirmed" ? base : lighten(base, 0.45);
}

/** The centre of an ego view: black where the SVG draws a black ring. */
export const CENTRE_COLOUR = "#111111";
const EDGE_CHECKED = "#888888";
const EDGE_UNCHECKED = "#d0d0d0";
const DIMMED = "#ececec";

/**
 * Colour of an edge. Sigma draws no dashes, so "nobody has confirmed this" is a
 * paler line. Dimmed edges are those not touching the selection.
 */
export function edgeColour(
  edge: Pick<MapEdge, "n_confirmed" | "from_entity_id" | "to_entity_id">,
  selected: string | null,
): string {
  if (selected !== null && edge.from_entity_id !== selected && edge.to_entity_id !== selected) {
    return DIMMED;
  }
  return isUnchecked(edge) ? EDGE_UNCHECKED : EDGE_CHECKED;
}

/** Edge width in pixels: more documents behind a relation, a heavier line. */
export function edgeSize(edge: Pick<MapEdge, "n_documents">): number {
  return Math.min(0.6 + edge.n_documents * 0.4, 3);
}

/**
 * The edges that should be in the Sigma graph: both ends present, and the
 * relation seen once. The payload can repeat a pair under a different link type
 * and graphology (non-multi) refuses a second edge between the same two nodes,
 * so the heavier one wins instead of an exception taking the map down.
 */
export function drawableEdges(nodes: MapNode[], edges: MapEdge[]): MapEdge[] {
  const ids = new Set(nodes.map((n) => n.entity_id));
  const best = new Map<string, MapEdge>();
  for (const e of edges) {
    if (!ids.has(e.from_entity_id) || !ids.has(e.to_entity_id)) continue;
    if (e.from_entity_id === e.to_entity_id) continue;
    const key = [e.from_entity_id, e.to_entity_id].sort().join("\u0000");
    const held = best.get(key);
    if (!held || e.n_documents > held.n_documents) best.set(key, e);
  }
  return [...best.values()];
}

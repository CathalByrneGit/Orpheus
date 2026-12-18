<script lang="ts">
  import Graph from "graphology";
  import forceAtlas2 from "graphology-layout-forceatlas2";
  import Sigma from "sigma";
  import { onMount, untrack } from "svelte";
  import {
    CENTRE_COLOUR,
    drawableEdges,
    edgeColour,
    edgeSize,
    isDimmed,
    isVisible,
    neighboursOf,
    nodeColour,
    sigmaNodeSize,
    type MapEdge,
    type MapNode,
  } from "./graph";

  interface Props {
    nodes: MapNode[];
    edges: MapEdge[];
    colours: Map<string, string>;
    centre: string | null;
    selectedId: string | null;
    hiddenTypes: Set<string>;
    hideIsolates: boolean;
    height: number;
    onSelect: (id: string | null) => void;
  }

  let { nodes, edges, colours, centre, selectedId, hiddenTypes, hideIsolates, height, onSelect }: Props =
    $props();

  let host: HTMLDivElement;
  let renderer: Sigma | null = null;
  let graph: Graph | null = null;

  // Everything the reducers read is held outside Svelte's reactivity and
  // refreshed by the effect below: Sigma calls the reducers from its own render
  // loop, which should not be tracked as a dependency of anything.
  let view = { selected: null as string | null, hidden: new Set<string>(), isolates: false, near: new Set<string>() };

  // The payload is fixed for the life of the page; see Map.svelte.
  const byId = untrack(() => new Map(nodes.map((n) => [n.entity_id, n])));

  /** Bring a page into the middle of the view, zoomed in enough to be found. */
  export function focus(id: string) {
    if (!renderer || !graph?.hasNode(id)) return;
    const pos = renderer.getNodeDisplayData(id);
    if (!pos) return;
    const camera = renderer.getCamera();
    camera.animate({ x: pos.x, y: pos.y, ratio: Math.min(camera.ratio, 0.25) }, { duration: 300 });
  }

  onMount(() => {
    graph = new Graph({ type: "undirected" });
    // Start on a disc rather than a point: ForceAtlas2 cannot separate nodes
    // that begin at identical coordinates.
    const n = nodes.length;
    nodes.forEach((node, i) => {
      const angle = (i / Math.max(n, 1)) * Math.PI * 2;
      const radius = Math.sqrt(i + 1) * 4;
      graph!.addNode(node.entity_id, {
        label: node.canonical_name.slice(0, 28),
        x: Math.cos(angle) * radius,
        y: Math.sin(angle) * radius,
        size: sigmaNodeSize(node.degree, node.entity_id === centre),
        color:
          node.entity_id === centre
            ? CENTRE_COLOUR
            : nodeColour(colours.get(node.type_id) ?? "#999999", node.status),
      });
    });
    for (const edge of drawableEdges(nodes, edges)) {
      graph.addEdge(edge.from_entity_id, edge.to_entity_id, {
        size: edgeSize(edge),
        color: edgeColour(edge, null),
        edge,
      });
    }

    // Barnes-Hut turns the repulsion from every pair into every node against a
    // tree of clusters, which is what makes a few thousand nodes settle in a
    // second instead of a minute. A fixed number of iterations, run
    // synchronously: the picture appears once, in its final place.
    if (graph.order > 1) {
      const settings = { ...forceAtlas2.inferSettings(graph), barnesHutOptimize: graph.order > 500, slowDown: 2 };
      forceAtlas2.assign(graph, { iterations: graph.order > 3000 ? 120 : 250, settings });
    }

    renderer = new Sigma(graph, host, {
      settings: {
        renderEdgeLabels: false,
        labelRenderedSizeThreshold: 7,
        labelDensity: 0.6,
        minCameraRatio: 0.02,
        maxCameraRatio: 4,
        hideEdgesOnMove: nodes.length > 4000,
      },
      nodeReducer: (key, data) => {
        const node = byId.get(key);
        if (!node) return {};
        if (!isVisible(node, view.hidden, view.isolates)) return { visibility: "hidden" };
        const out: Record<string, unknown> = {};
        if (isDimmed(key, view.selected, view.near)) {
          out.color = "#e6e6e6";
          out.labelVisibility = "hidden";
        }
        if (key === view.selected) {
          out.labelVisibility = "visible";
          out.zIndex = 2;
        }
        return out;
      },
      edgeReducer: (key, data, attrs) => {
        const a = graph!.source(key);
        const b = graph!.target(key);
        const na = byId.get(a);
        const nb = byId.get(b);
        if (!na || !nb || !isVisible(na, view.hidden, view.isolates) || !isVisible(nb, view.hidden, view.isolates)) {
          return { visibility: "hidden" };
        }
        return { color: edgeColour({ ...(attrs.edge as MapEdge), from_entity_id: a, to_entity_id: b }, view.selected) };
      },
    });

    renderer.on("clickNode", ({ node }) => onSelect(node === selectedId ? null : node));
    renderer.on("clickStage", () => onSelect(null));

    return () => {
      renderer?.kill();
      renderer = null;
    };
  });

  $effect(() => {
    view = {
      selected: selectedId,
      hidden: hiddenTypes,
      isolates: hideIsolates,
      near: selectedId ? neighboursOf(selectedId, edges) : new Set<string>(),
    };
    renderer?.refresh();
  });
</script>

<div bind:this={host} class="sigma" style:height="{height}px" role="application" aria-label="The corpus as a map"></div>

<style>
  .sigma {
    width: 100%;
  }
</style>

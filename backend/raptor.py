# ==========================================================
# Delhi Bus Transit - RAPTOR Routing Engine
# Round-bAsed Public Transit Optimized Router
# File: backend/raptor.py
# ==========================================================

import heapq
import json
import math
import os
import time

try:
    from .model import traffic_engine, haversine
except ImportError:
    from model import traffic_engine, haversine

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data')
DEFAULT_NETWORK_PATH = os.path.join(DATA_DIR, 'delhi_transit_network.json')

INF = float('inf')


def format_clock_time(minutes_from_midnight):
    """Formats minutes since midnight into 12-hour AM/PM clock string."""
    hrs = int(minutes_from_midnight // 60) % 24
    mins = int(round(minutes_from_midnight % 60))
    if mins >= 60:
        hrs = (hrs + 1) % 24
        mins = 0
    am_pm = "AM" if hrs < 12 else "PM"
    disp_hr = hrs if 1 <= hrs <= 12 else (hrs - 12 if hrs > 12 else 12)
    return f"{disp_hr:02d}:{mins:02d} {am_pm}"


def format_duration(total_mins):
    """Formats numeric minutes into readable duration text like '1 hr 20 min'."""
    total_mins = round(total_mins)
    hrs = int(total_mins // 60)
    mins = int(total_mins % 60)
    if hrs > 0 and mins > 0:
        return f"{hrs} hr {mins} min"
    elif hrs > 0:
        return f"{hrs} hr"
    return f"{mins} min"


class RaptorRouter:
    """
    Round-bAsed Public Transit Optimized Router (RAPTOR) adapted for
    Delhi's headway-based DTC bus network and hourly traffic speed model.

    Preprocessing structures (built once at startup):
      - routes: directional bus routes with ordered stop lists
      - route_stops[r_idx]: ordered stop IDs for route r_idx
      - route_segments[r_idx]: precomputed street distances (haversine * 1.18)
      - stop_routes[stop_id]: [(r_idx, stop_pos), ...] lookup table
      - footpaths[stop_id]: [(neighbor_stop_id, dist_km, walk_mins), ...]
    """

    def __init__(self, network_path=DEFAULT_NETWORK_PATH, traffic_model=None, max_footpath_km=1.5):
        self.network_path = network_path
        self.traffic_model = traffic_model if traffic_model is not None else traffic_engine
        self.max_footpath_km = max_footpath_km

        self.stops = {}
        self.routes = []
        self.route_stops = []
        self.route_segments = []
        self.stop_routes = {}
        self.footpaths = {}
        self.served_stops = set()
        self.route_lookup = {}

        self._load_and_preprocess()

    def _load_and_preprocess(self):
        """Loads transit JSON and builds RAPTOR lookup tables once at startup."""
        with open(self.network_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        self.stops = data.get("stops", {})
        raw_routes = data.get("routes", [])

        # Expand bidirectional routes (circular ring_express routes stay directional)
        self.routes = []
        for r in raw_routes:
            self.routes.append(r)
            if not r["route_id"].startswith("ring_express"):
                rev_r = dict(r)
                rev_r["route_id"] = f"{r['route_id']}_rev"
                rev_r["name"] = f"{r['name']} (Rev)"
                rev_r["long_name"] = (
                    " ↔ ".join(reversed(r["long_name"].split(" ↔ ")))
                    if " ↔ " in r["long_name"]
                    else f"{r['long_name']} (Return)"
                )
                rev_r["stops"] = list(reversed(r["stops"]))
                self.routes.append(rev_r)

        self.route_lookup = {r["route_id"]: r for r in self.routes}
        self.stop_routes = {sid: [] for sid in self.stops}
        self.route_stops = []
        self.route_segments = []
        self.served_stops = set()

        for r_idx, r in enumerate(self.routes):
            ordered_stops = [sid for sid in r["stops"] if sid in self.stops]
            self.route_stops.append(ordered_stops)

            for pos, sid in enumerate(ordered_stops):
                self.stop_routes[sid].append((r_idx, pos))
                self.served_stops.add(sid)

            # Precompute inter-stop road-adjusted distances once (saves haversine work per query)
            segs = []
            for i in range(len(ordered_stops) - 1):
                s1 = self.stops[ordered_stops[i]]
                s2 = self.stops[ordered_stops[i + 1]]
                dist_km = haversine(s1["lat"], s1["lng"], s2["lat"], s2["lng"]) * 1.18
                segs.append(dist_km)
            self.route_segments.append(segs)

        # Precompute inter-stop footpaths within max_footpath_km at 4.5 km/h
        self.footpaths = {sid: [] for sid in self.stops}
        stop_ids = [sid for sid in self.stops if sid in self.served_stops]
        for i in range(len(stop_ids)):
            s1_id = stop_ids[i]
            s1 = self.stops[s1_id]
            for j in range(i + 1, len(stop_ids)):
                s2_id = stop_ids[j]
                s2 = self.stops[s2_id]
                dist_km = haversine(s1["lat"], s1["lng"], s2["lat"], s2["lng"])
                if 0.0 < dist_km <= self.max_footpath_km:
                    walk_mins = round((dist_km / 4.5) * 60.0, 1)
                    self.footpaths[s1_id].append((s2_id, round(dist_km, 2), walk_mins))
                    self.footpaths[s2_id].append((s1_id, round(dist_km, 2), walk_mins))

        for sid in self.footpaths:
            self.footpaths[sid].sort(key=lambda x: x[2])

    def find_nearest_stops(self, lat, lng, max_results=3, max_radius_km=3.0, only_served=True):
        """Finds closest transit stops within max_radius_km, falling back to nearest stops."""
        pool = (
            [(sid, self.stops[sid]) for sid in self.served_stops]
            if only_served
            else list(self.stops.items())
        )
        candidates = []
        for sid, s in pool:
            dist = haversine(lat, lng, s["lat"], s["lng"])
            if dist <= max_radius_km:
                candidates.append((dist, sid, s))
        candidates.sort(key=lambda x: x[0])

        if not candidates:
            all_stops = [(haversine(lat, lng, s["lat"], s["lng"]), sid, s) for sid, s in pool]
            all_stops.sort(key=lambda x: x[0])
            return all_stops[:max_results]
        return candidates[:max_results]

    def _compute_route_hop_times(self, hour):
        """
        Precomputes per-hop travel time, free-flow time, empirical ONDC stop dwell,
        and empirical route crowd score at `hour`. Called once per query.
        """
        hop_cache = []
        route_crowds = []
        for r_idx, r in enumerate(self.routes):
            corridor_id = r.get("corridor")
            ff_speed = self.traffic_model.corridors.get(corridor_id, {}).get("free_flow_speed", 42.0)
            dwell_mins = self.traffic_model.get_stop_dwell_mins(hour, r.get("route_id"))
            crowd_label, crowd_score = self.traffic_model.get_route_crowd(hour, r.get("route_id"))
            route_crowds.append((crowd_label, crowd_score))

            ordered = self.route_stops[r_idx]
            segs = self.route_segments[r_idx]
            route_hops = []
            for i, seg_dist in enumerate(segs):
                s1 = self.stops[ordered[i]]
                seg_mins, _ = self.traffic_model.calculate_segment_time(
                    seg_dist, corridor_id=corridor_id, lat=s1["lat"], lng=s1["lng"], hour=hour
                )
                ff_mins = (seg_dist / ff_speed) * 60.0
                route_hops.append((seg_dist, seg_mins + dwell_mins, ff_mins + dwell_mins))
            hop_cache.append(route_hops)
        return hop_cache, route_crowds

    def run_dijkstra_baseline(self, orig_stops, dest_stop_map, hop_cache, base_mins=540):
        """
        Lightweight time-dependent Dijkstra baseline over the expanded transit graph.
        Used for live algorithmic comparison against RAPTOR (runtime & relaxed nodes).
        """
        t0 = time.perf_counter()
        dist = {}
        pq = []
        for o_dist, o_sid, _ in orig_stops:
            t_walk = base_mins + round((o_dist / 4.5) * 60.0, 1)
            if t_walk < dist.get(o_sid, INF):
                dist[o_sid] = t_walk
                heapq.heappush(pq, (t_walk, o_sid))

        relaxed = 0
        best_goal = INF
        while pq:
            cur_t, u = heapq.heappop(pq)
            if cur_t > dist.get(u, INF) or cur_t >= best_goal:
                continue
            relaxed += 1
            if u in dest_stop_map:
                goal_t = cur_t + dest_stop_map[u][1]
                if goal_t < best_goal:
                    best_goal = goal_t

            # Relax forward transit edges along routes serving u
            for r_idx, pos in self.stop_routes.get(u, []):
                r_stops = self.route_stops[r_idx]
                if pos >= len(r_stops) - 1:
                    continue
                wait_cost = self._find_board_cost(r_idx, is_transfer=(cur_t > dist.get(u, INF)))
                seg_time = hop_cache[r_idx][pos][1]
                nxt = r_stops[pos + 1]
                cand = cur_t + (wait_cost * 0.5) + seg_time
                if cand < dist.get(nxt, INF):
                    dist[nxt] = cand
                    heapq.heappush(pq, (cand, nxt))

            # Relax footpaths
            for q, _, fp_mins in self.footpaths.get(u, []):
                cand = cur_t + fp_mins
                if cand < dist.get(q, INF):
                    dist[q] = cand
                    heapq.heappush(pq, (cand, q))

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "dijkstra_solve_ms": elapsed_ms,
            "dijkstra_nodes_relaxed": relaxed,
            "dijkstra_best_mins": round(best_goal - base_mins, 1) if best_goal < INF else None
        }

    def _find_board_cost(self, route_idx, is_transfer):
        """Expected waiting time when boarding route_idx (half headway + optional transfer buffer)."""
        headway = self.routes[route_idx].get("headway_mins", 10)
        base_wait = headway / 2.0
        return round(base_wait + (2.0 if is_transfer else 0.0), 1)

    def _reconstruct_chain(self, parent_tables, end_round, dest_stop_id, final_leg=None):
        """
        Backtracks parent pointers from (end_round, dest_stop_id) back to Round 0 origin access.
        Returns ordered list of step dicts or None if an invalid cycle/self-transfer occurs.
        """
        chain = []
        if final_leg is not None:
            chain.append(final_leg)

        curr_round = end_round
        curr_stop = dest_stop_id
        visited_stops = set()

        while curr_round >= 0:
            if curr_stop in visited_stops:
                return None
            visited_stops.add(curr_stop)

            step = parent_tables[curr_round].get(curr_stop)
            if not step:
                return None

            chain.append(step)
            if step["type"] == "origin_walk":
                break
            elif step["type"] == "footpath":
                curr_stop = step["from_stop"]
                curr_round = step["prev_round"]
            elif step["type"] == "transit":
                curr_stop = step["board_stop"]
                curr_round = step["prev_round"]
            else:
                return None

        chain.reverse()

        # Reject redundant same-route loops or immediate reverse direction hops
        transit_steps = [s for s in chain if s["type"] == "transit"]
        if not transit_steps:
            return None
        for i in range(len(transit_steps) - 1):
            r_a = self.routes[transit_steps[i]["route_idx"]]["route_id"].replace("_rev", "")
            r_b = self.routes[transit_steps[i + 1]["route_idx"]]["route_id"].replace("_rev", "")
            if r_a == r_b:
                return None

        return chain

    def _format_candidate_option(
        self, chain, d_sid, d_walk_km, d_walk_mins,
        orig_name, dest_name, orig_coord, dest_coord,
        base_mins, hour, raptor_round
    ):
        """
        Converts a reconstructed RAPTOR chain into the exact `/api/directions` option format,
        preserving all legacy fields and adding additive RAPTOR metadata.
        """
        origin_step = chain[0]
        if origin_step["type"] != "origin_walk":
            return None

        o_sid = origin_step["stop_id"]
        o_walk_km = origin_step["walk_km"]
        o_walk_mins = origin_step["walk_mins"]

        transit_steps = [s for s in chain if s["type"] == "transit"]
        footpath_steps = [s for s in chain if s["type"] == "footpath"]
        transfers_count = max(0, len(transit_steps) - 1)

        # Build sequential itinerary legs and compute totals matching legacy metrics
        legs = []
        curr_mins = base_mins
        total_in_vehicle = 0.0
        total_free_flow = 0.0
        total_wait_mins = 0.0
        total_extra_walk_km = 0.0
        total_extra_walk_mins = 0.0
        stop_coords = []
        route_names = []
        transfer_hubs = []

        if o_walk_km > 0.15:
            w1_start = format_clock_time(curr_mins)
            curr_mins += o_walk_mins
            w1_end = format_clock_time(curr_mins)
            legs.append({
                "type": "connect",
                "instruction": f"Boarding access to {self.stops[o_sid]['name']}",
                "distance_km": round(o_walk_km, 2),
                "duration_mins": round(o_walk_mins, 1),
                "start_clock_time": w1_start,
                "end_clock_time": w1_end,
                "time_window": f"{w1_start} – {w1_end}",
                "from_stop": orig_name,
                "to_stop": self.stops[o_sid]["name"]
            })
        else:
            curr_mins += o_walk_mins

        for step in chain[1:]:
            if step["type"] == "transit":
                route = self.routes[step["route_idx"]]
                route_names.append(route["name"])
                board_wait = step["wait_mins"]
                total_wait_mins += board_wait

                if legs and legs[-1]["type"] == "transit":
                    # Same-stop platform transfer leg
                    xfer_stop_name = self.stops[step["board_stop"]]["name"]
                    transfer_hubs.append(xfer_stop_name)
                    xfer_start = format_clock_time(curr_mins)
                    curr_mins += board_wait
                    xfer_end = format_clock_time(curr_mins)
                    legs.append({
                        "type": "transfer",
                        "instruction": f"Transfer at {xfer_stop_name} (~{board_wait:.0f} min bus connection)",
                        "transfer_stop": xfer_stop_name,
                        "duration_mins": round(board_wait, 1),
                        "start_clock_time": xfer_start,
                        "end_clock_time": xfer_end,
                        "time_window": f"{xfer_start} – {xfer_end}"
                    })
                else:
                    curr_mins += board_wait

                bus_start = format_clock_time(curr_mins)
                seg_dur = step["in_vehicle_mins"]
                curr_mins += seg_dur
                bus_end = format_clock_time(curr_mins)

                total_in_vehicle += seg_dur
                total_free_flow += step["free_flow_mins"]

                sub_stops = self.route_stops[step["route_idx"]][step["board_idx"]:step["alight_idx"] + 1]
                for idx_s, sid in enumerate(sub_stops):
                    st = self.stops[sid]
                    coord = [st["lat"], st["lng"]]
                    if not stop_coords or stop_coords[-1] != coord:
                        stop_coords.append(coord)

                c_status = self.traffic_model.get_corridor_speed(route.get("corridor"), hour)
                leg_delay = max(0.0, seg_dur - step["free_flow_mins"])
                avg_spd = round((step["distance_km"] / (seg_dur / 60.0)), 1) if seg_dur > 0 else 15.0
                to_stop_name = self.stops[step["alight_stop"]]["name"]
                from_stop_name = self.stops[step["board_stop"]]["name"]

                is_final_bus = (step is transit_steps[-1])
                instr = (
                    f"Board {route['name']} towards {to_stop_name}"
                    if (is_final_bus or len(transit_steps) == 1)
                    else f"Board {route['name']} to {to_stop_name}"
                )

                legs.append({
                    "type": "transit",
                    "route_id": route["route_id"],
                    "route_name": route["name"],
                    "long_name": route["long_name"],
                    "instruction": instr,
                    "from_stop": from_stop_name,
                    "to_stop": to_stop_name,
                    "stop_count": max(1, len(sub_stops) - 1),
                    "stops_list": [self.stops[sid]["name"] for sid in sub_stops],
                    "distance_km": round(step["distance_km"], 2),
                    "duration_mins": round(seg_dur, 1),
                    "start_clock_time": bus_start,
                    "end_clock_time": bus_end,
                    "time_window": f"{bus_start} – {bus_end}",
                    "traffic_delay_mins": round(leg_delay, 1),
                    "avg_speed_kmh": avg_spd,
                    "corridor_name": c_status.get("name", "Delhi Corridor"),
                    "statutory_bus_speed_limit_kmh": c_status.get("statutory_bus_speed_limit_kmh", 40),
                    "statutory_cars_speed_limit_kmh": c_status.get("statutory_cars_speed_limit_kmh", 50),
                    "guideline_authority": c_status.get("guideline_authority", "Delhi Traffic Police Speed Regulation"),
                    "speed_limit_compliance": c_status.get("speed_limit_compliance", "Within Guideline Limit")
                })

            elif step["type"] == "footpath":
                from_name = self.stops[step["from_stop"]]["name"]
                to_name = self.stops[step["to_stop"]]["name"]
                transfer_hubs.append(to_name)
                fp_start = format_clock_time(curr_mins)
                curr_mins += step["walk_mins"]
                fp_end = format_clock_time(curr_mins)
                total_extra_walk_km += step["walk_km"]
                total_extra_walk_mins += step["walk_mins"]
                legs.append({
                    "type": "transfer",
                    "instruction": f"Walk transfer from {from_name} to {to_name} ({step['walk_km']} km)",
                    "transfer_stop": to_name,
                    "distance_km": round(step["walk_km"], 2),
                    "duration_mins": round(step["walk_mins"], 1),
                    "start_clock_time": fp_start,
                    "end_clock_time": fp_end,
                    "time_window": f"{fp_start} – {fp_end}"
                })

        if d_walk_km > 0.35:
            w2_start = format_clock_time(curr_mins)
            curr_mins += d_walk_mins
            w2_end = format_clock_time(curr_mins)
            legs.append({
                "type": "connect",
                "instruction": f"Reach destination ({dest_name}) from bus stop",
                "distance_km": round(d_walk_km, 2),
                "duration_mins": round(d_walk_mins, 1),
                "start_clock_time": w2_start,
                "end_clock_time": w2_end,
                "time_window": f"{w2_start} – {w2_end}",
                "from_stop": self.stops[d_sid]["name"],
                "to_stop": dest_name
            })
        else:
            curr_mins += d_walk_mins

        total_duration = max(1.0, curr_mins - base_mins)
        departure_clock = format_clock_time(base_mins)
        arrival_clock = format_clock_time(base_mins + total_duration)
        formatted_dur = format_duration(total_duration)
        traffic_delay = max(0.0, total_in_vehicle - total_free_flow)

        # Compute crowd label & numeric score from empirical ONDC per-route ridership
        crowd_scores = []
        for s in transit_steps:
            r_obj = self.routes[s["route_idx"]]
            _, c_score = self.traffic_model.get_route_crowd(hour, r_obj["route_id"])
            crowd_scores.append(c_score)
        avg_crowd_score = round(sum(crowd_scores) / len(crowd_scores), 3) if crowd_scores else 0.4
        if avg_crowd_score >= 0.55:
            crowd_label = "High"
        elif avg_crowd_score >= 0.28:
            crowd_label = "Moderate"
        else:
            crowd_label = "Low"

        # Free-flow uncongested baseline vs traffic-adjusted RAPTOR comparison (no synthetic offsets)
        free_flow_baseline = max(1.0, total_duration - traffic_delay)
        diff_mins = abs(total_duration - free_flow_baseline)
        delay_pct = round((diff_mins / free_flow_baseline) * 100.0, 1)

        total_walk_km = round(o_walk_km + total_extra_walk_km + d_walk_km, 2)
        total_walk_mins = round(o_walk_mins + total_extra_walk_mins + d_walk_mins, 1)

        if transfers_count == 0:
            r0 = self.routes[transit_steps[0]["route_idx"]]
            option_id = f"direct_{r0['route_id']}"
            title = f"Direct: {r0['name']}"
            summary_route = r0["name"]
            note = (
                f"Free-flow baseline: {round(free_flow_baseline, 1)}m | "
                f"GPS+ONDC traffic impact: +{round(traffic_delay, 1)}m ({delay_pct}% congestion overhead)."
            )
        else:
            r_ids = "_".join(self.routes[s["route_idx"]]["route_id"] for s in transit_steps)
            option_id = f"raptor_r{raptor_round}_{r_ids}"
            summary_route = " ➔ ".join(route_names)
            title = f"Transfer: {summary_route}" if transfers_count == 1 else f"{transfers_count}-Transfer: {summary_route}"
            note = (
                f"RAPTOR {transfers_count}-transfer route (Round {raptor_round}); "
                f"free-flow baseline {round(free_flow_baseline, 1)}m (+{round(traffic_delay, 1)}m congestion delay)."
            )

        waypoints = [(c[0], c[1]) for c in stop_coords]
        result = {
            "option_id": option_id,
            "title": title,
            "summary_route": summary_route,
            "routing_algorithm": "RAPTOR",
            "raptor_round": raptor_round,
            "total_duration_mins": round(total_duration, 1),
            "formatted_duration": formatted_dur,
            "departure_clock_time": departure_clock,
            "arrival_clock_time": arrival_clock,
            "journey_time_statement": f"Will take {formatted_dur} to complete (Departs {departure_clock} ➔ Arrives {arrival_clock})",
            "in_vehicle_mins": round(total_in_vehicle, 1),
            "total_walk_km": total_walk_km,
            "total_walk_mins": total_walk_mins,
            "wait_time_mins": round(total_wait_mins, 1),
            "transfers_count": transfers_count,
            "traffic_delay_mins": round(traffic_delay, 1),
            "crowd_level": crowd_label,
            "crowd_score": avg_crowd_score,
            "google_maps_comparison": {
                "google_maps_time_mins": round(free_flow_baseline, 1),
                "model_time_mins": round(total_duration, 1),
                "difference_mins": round(diff_mins, 1),
                "accuracy_match_pct": round(max(0.0, 100.0 - delay_pct), 1),
                "comparison_source": "Free-Flow Transit Baseline (GPS+ONDC Delta)",
                "note": note
            },
            "legs": legs,
            "path_coordinates": stop_coords,
            "_raw_waypoints": waypoints
        }

        if transfer_hubs:
            result["transfer_hub"] = " ➔ ".join(transfer_hubs)

        return result

    def _reconstruct_chain_by_node(self, step_nodes, start_node_id, final_leg=None):
        """Follows exact parent `prev_node_id` pointers back to Round 0 origin walk."""
        chain = []
        if final_leg is not None:
            chain.append(final_leg)

        curr_id = start_node_id
        visited_stops = set()
        while curr_id is not None:
            step = step_nodes.get(curr_id)
            if not step:
                return None
            stop_key = step.get("alight_stop") or step.get("to_stop") or step.get("stop_id")
            if stop_key in visited_stops:
                return None
            visited_stops.add(stop_key)
            chain.append(step)
            curr_id = step.get("prev_node_id")

        chain.reverse()
        transit_steps = [s for s in chain if s["type"] == "transit"]
        if not transit_steps:
            return None
        for i in range(len(transit_steps) - 1):
            r_a = self.routes[transit_steps[i]["route_idx"]]["route_id"].replace("_rev", "")
            r_b = self.routes[transit_steps[i + 1]["route_idx"]]["route_id"].replace("_rev", "")
            if r_a == r_b:
                return None
        return chain

    @staticmethod
    def _is_pareto_dominated(bag, cand_arr, cand_k, cand_crowd):
        """True if an existing label dominates (cand_arr, cand_k, cand_crowd) across all criteria."""
        for e_arr, e_k, e_crowd in bag:
            if e_arr <= cand_arr + 0.05 and e_k <= cand_k and e_crowd <= cand_crowd + 0.02:
                return True
        return False

    def search(
        self,
        orig_lat, orig_lng, orig_name,
        dest_lat, dest_lng, dest_name,
        base_mins=540, hour=9,
        max_transfers=3, preference="fastest", max_options=3
    ):
        """
        Executes multi-criteria RAPTOR (Pareto arrival_time + crowd_score per round)
        up to `max_transfers` (default K=3 => 4 rounds), alongside a live Dijkstra baseline check.
        """
        t_raptor_start = time.perf_counter()
        max_transfers = max(0, min(5, int(max_transfers)))
        max_rounds = max_transfers + 1

        orig_stops = self.find_nearest_stops(orig_lat, orig_lng, max_results=3, only_served=True)
        dest_stops = self.find_nearest_stops(dest_lat, dest_lng, max_results=3, only_served=True)

        dest_stop_map = {}
        for d_dist, d_sid, _ in dest_stops:
            d_walk_mins = round((d_dist / 4.5) * 60.0, 1)
            dest_stop_map[d_sid] = (d_dist, d_walk_mins)

        hop_cache, route_crowds = self._compute_route_hop_times(hour)
        dijkstra_meta = self.run_dijkstra_baseline(orig_stops, dest_stop_map, hop_cache, base_mins=base_mins)

        # Multi-label Pareto bags:
        # tau_bags[k][sid] = [(arr_time, crowd_score, node_id), ...] (up to 2 non-dominated per round)
        # best_bags[sid]   = [(arr_time, round_k, crowd_score), ...] across rounds
        tau_bags = [{} for _ in range(max_rounds + 1)]
        best_bags = {}
        step_nodes = {}
        next_node_id = 1
        marked_stops = set()

        for o_dist, o_sid, _ in orig_stops:
            o_walk_mins = round((o_dist / 4.5) * 60.0, 1)
            arr_t = base_mins + o_walk_mins
            nid = next_node_id
            next_node_id += 1
            step_nodes[nid] = {
                "type": "origin_walk",
                "stop_id": o_sid,
                "walk_km": o_dist,
                "walk_mins": o_walk_mins,
                "arr_time": arr_t,
                "prev_node_id": None
            }
            tau_bags[0][o_sid] = [(arr_t, 0.0, nid)]
            best_bags[o_sid] = [(arr_t, 0, 0.0)]
            marked_stops.add(o_sid)

        best_target_arrival = INF
        candidate_options = []
        rounds_executed = 0

        for k in range(1, max_rounds + 1):
            if not marked_stops:
                break
            rounds_executed = k

            tau_bags[k] = {sid: list(lbls) for sid, lbls in tau_bags[k - 1].items()}
            is_transfer_round = (k > 1)

            Q = {}
            for sid in marked_stops:
                for r_idx, pos in self.stop_routes.get(sid, []):
                    last_pos = len(self.route_stops[r_idx]) - 1
                    if pos >= last_pos:
                        continue
                    if r_idx not in Q or pos < Q[r_idx]:
                        Q[r_idx] = pos

            marked_stops = set()

            for r_idx, start_pos in Q.items():
                r_stops = self.route_stops[r_idx]
                r_hops = hop_cache[r_idx]
                _, r_crowd_score = route_crowds[r_idx]
                wait_mins = self._find_board_cost(r_idx, is_transfer=is_transfer_round)

                # Track up to 2 active on-board Pareto states along route scan (earliest vs least-crowded)
                active_trips = []

                for pos in range(start_pos, len(r_stops)):
                    sid = r_stops[pos]

                    # 1. Advance all active on-board trips along this route by 1 stop hop
                    new_active = []
                    for trip in active_trips:
                        seg_dist, seg_in_veh, seg_ff = r_hops[pos - 1]
                        trip["cum_dist"] += seg_dist
                        trip["cum_veh"] += seg_in_veh
                        trip["cum_ff"] += seg_ff
                        alighting_arr = trip["board_dep"] + trip["cum_veh"]
                        trip_crowd = round((trip["prev_crowd"] * (k - 1) + r_crowd_score) / k, 3)

                        step_record = {
                            "type": "transit",
                            "route_idx": r_idx,
                            "board_stop": trip["board_stop"],
                            "board_idx": trip["board_pos"],
                            "alight_stop": sid,
                            "alight_idx": pos,
                            "wait_mins": wait_mins,
                            "distance_km": trip["cum_dist"],
                            "in_vehicle_mins": trip["cum_veh"],
                            "free_flow_mins": trip["cum_ff"],
                            "arr_time": alighting_arr,
                            "crowd_score": trip_crowd,
                            "prev_round": k - 1,
                            "prev_node_id": trip["prev_node_id"]
                        }

                        if sid in dest_stop_map:
                            d_dist, d_walk_mins = dest_stop_map[sid]
                            total_arr = alighting_arr + d_walk_mins
                            if total_arr <= best_target_arrival + 35.0:
                                if total_arr < best_target_arrival:
                                    best_target_arrival = total_arr
                                full_chain = self._reconstruct_chain_by_node(
                                    step_nodes, trip["prev_node_id"], final_leg=step_record
                                )
                                if full_chain:
                                    opt = self._format_candidate_option(
                                        full_chain, sid, d_dist, d_walk_mins,
                                        orig_name, dest_name,
                                        (orig_lat, orig_lng), (dest_lat, dest_lng),
                                        base_mins, hour, raptor_round=k
                                    )
                                    if opt:
                                        candidate_options.append(opt)

                        # Pareto dominance test (arrival_time, round_k, crowd_score) + target pruning
                        if alighting_arr < best_target_arrival + 15.0:
                            existing_bag = best_bags.get(sid, [])
                            if not self._is_pareto_dominated(existing_bag, alighting_arr, k, trip_crowd):
                                nid = next_node_id
                                next_node_id += 1
                                step_nodes[nid] = step_record

                                # Keep non-dominated labels in round bag (max 2 to guarantee sub-millisecond speed)
                                cur_r_bag = [
                                    lbl for lbl in tau_bags[k].get(sid, [])
                                    if not (alighting_arr <= lbl[0] and trip_crowd <= lbl[1])
                                ]
                                cur_r_bag.append((alighting_arr, trip_crowd, nid))
                                cur_r_bag.sort(key=lambda x: (x[0], x[1]))
                                tau_bags[k][sid] = cur_r_bag[:2]

                                best_bags[sid] = [
                                    lbl for lbl in existing_bag
                                    if not (alighting_arr <= lbl[0] and k <= lbl[1] and trip_crowd <= lbl[2])
                                ] + [(alighting_arr, k, trip_crowd)]
                                best_bags[sid].sort(key=lambda x: (x[0], x[2]))
                                best_bags[sid] = best_bags[sid][:3]

                                marked_stops.add(sid)

                        new_active.append(trip)

                    active_trips = new_active

                    # 2. Check whether Round k-1 labels at `sid` improve on-board trips (faster OR less crowded)
                    if pos < len(r_stops) - 1 and sid in tau_bags[k - 1]:
                        for prev_arr, prev_crowd, prev_nid in tau_bags[k - 1][sid]:
                            cand_dep = prev_arr + wait_mins
                            cand_crowd = round((prev_crowd * (k - 1) + r_crowd_score) / k, 3)
                            dominated = False
                            for trip in active_trips:
                                curr_t = trip["board_dep"] + trip["cum_veh"]
                                curr_c = round((trip["prev_crowd"] * (k - 1) + r_crowd_score) / k, 3)
                                if curr_t <= cand_dep + 0.05 and curr_c <= cand_crowd + 0.02:
                                    dominated = True
                                    break
                            if not dominated:
                                active_trips = [
                                    t for t in active_trips
                                    if not (cand_dep <= t["board_dep"] + t["cum_veh"] and cand_crowd <= round((t["prev_crowd"] * (k - 1) + r_crowd_score) / k, 3))
                                ]
                                active_trips.append({
                                    "board_pos": pos,
                                    "board_stop": sid,
                                    "board_dep": cand_dep,
                                    "cum_dist": 0.0,
                                    "cum_veh": 0.0,
                                    "cum_ff": 0.0,
                                    "prev_crowd": prev_crowd,
                                    "prev_node_id": prev_nid
                                })
                                active_trips.sort(key=lambda t: t["board_dep"])
                                active_trips = active_trips[:2]

            # 3. Relax precomputed footpaths from stops improved by transit in Round k
            if k < max_rounds and marked_stops:
                newly_walked = set()
                for p in list(marked_stops):
                    for p_arr, p_crowd, p_nid in tau_bags[k].get(p, []):
                        p_step = step_nodes.get(p_nid)
                        if not p_step or p_step["type"] != "transit":
                            continue
                        for q, fp_km, fp_mins in self.footpaths.get(p, []):
                            foot_arr = p_arr + fp_mins
                            if foot_arr >= best_target_arrival + 15.0:
                                continue
                            existing_bag = best_bags.get(q, [])
                            if not self._is_pareto_dominated(existing_bag, foot_arr, k, p_crowd):
                                nid = next_node_id
                                next_node_id += 1
                                step_nodes[nid] = {
                                    "type": "footpath",
                                    "from_stop": p,
                                    "to_stop": q,
                                    "walk_km": fp_km,
                                    "walk_mins": fp_mins,
                                    "dep_time": p_arr,
                                    "arr_time": foot_arr,
                                    "prev_round": k,
                                    "prev_node_id": p_nid
                                }

                                cur_r_bag = tau_bags[k].get(q, []) + [(foot_arr, p_crowd, nid)]
                                cur_r_bag.sort(key=lambda x: (x[0], x[1]))
                                tau_bags[k][q] = cur_r_bag[:2]

                                best_bags[q] = existing_bag + [(foot_arr, k, p_crowd)]
                                best_bags[q].sort(key=lambda x: (x[0], x[2]))
                                best_bags[q] = best_bags[q][:3]
                                newly_walked.add(q)

                                if q in dest_stop_map:
                                    d_dist, d_walk_mins = dest_stop_map[q]
                                    total_arr = foot_arr + d_walk_mins
                                    if total_arr <= best_target_arrival + 35.0:
                                        if total_arr < best_target_arrival:
                                            best_target_arrival = total_arr
                                        full_chain = self._reconstruct_chain_by_node(step_nodes, nid)
                                        if full_chain:
                                            opt = self._format_candidate_option(
                                                full_chain, q, d_dist, d_walk_mins,
                                                orig_name, dest_name,
                                                (orig_lat, orig_lng), (dest_lat, dest_lng),
                                                base_mins, hour, raptor_round=k
                                            )
                                            if opt:
                                                candidate_options.append(opt)

                marked_stops.update(newly_walked)

        # Deduplicate options by summary route keeping best variant according to preference
        if preference in ("balanced", "least_crowded"):
            candidate_options.sort(key=lambda x: (
                x["crowd_score"],
                x["total_duration_mins"] + (5.0 * x["transfers_count"]),
                x["transfers_count"]
            ))
        elif preference == "least_walking":
            candidate_options.sort(key=lambda x: (x["total_walk_km"], x["total_duration_mins"], x["transfers_count"]))
        elif preference == "fewer_transfers":
            candidate_options.sort(key=lambda x: (x["transfers_count"], x["total_duration_mins"], x["total_walk_km"]))
        else:
            candidate_options.sort(key=lambda x: (
                x["total_duration_mins"] + (5.0 * x["transfers_count"]),
                x["transfers_count"],
                x["total_walk_km"]
            ))

        unique_options = []
        seen_routes = set()
        for opt in candidate_options:
            if opt["summary_route"] not in seen_routes:
                seen_routes.add(opt["summary_route"])
                unique_options.append(opt)

        top_options = unique_options[:max_options]
        raptor_ms = round((time.perf_counter() - t_raptor_start) * 1000.0, 2)

        meta = {
            "routing_algorithm": "RAPTOR",
            "max_transfers": max_transfers,
            "rounds_executed": rounds_executed,
            "footpath_links_count": sum(len(v) for v in self.footpaths.values()) // 2,
            "raptor_solve_ms": raptor_ms,
            "dijkstra_baseline": dijkstra_meta
        }
        return top_options, meta

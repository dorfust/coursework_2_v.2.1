#!/usr/bin/env python3
"""visualize_starlink_physical.py - standalone 3D view of the Starlink-like topology.

Usage (from the project folder):
    python probes/starlink_topology/visualize_starlink_physical.py
    python probes/starlink_topology/visualize_starlink_physical.py --walker
    python probes/starlink_topology/visualize_starlink_physical.py \
        --save topology.gif --no-show
    python probes/starlink_topology/visualize_starlink_physical.py \
        --snapshot topology.png --no-show

The script reads an OrbitConfig from --config (default
configs/simulation_n132.json; a training Config such as configs/n132.json is
also accepted), forces topology_model="starlink_physical" unless
--topology-model is given, and animates:

  * the Earth as an opaque sphere;
  * every orbital plane as a thin coloured circle;
  * each satellite as a small circle moving along its orbit;
  * every current ISL as a line: intra-plane links in one colour, inter-plane
    links coloured by the left/right port side (+1 / -1) from
    geometry.starlink_port_sides.

In interactive mode the figure also has Play/Pause/Stop buttons
("Проиграть", "Пауза", "Стоп"); Stop returns to --start-s. The buttons are not
written into saved GIF/MP4 files.

The port colour on an edge can flip when a satellite crosses the intersection of
two orbital planes, while the undirected adjacency may stay unchanged. Use
--edge-colors type to colour by edge type instead.

Options:
    --config PATH          simulation or training JSON (default simulation_n132.json)
    --topology-model NAME  starlink_physical (default) or starlink_grid
    --walker               use phase_mode="walker" (Walker Delta-like) instead of
                           the phase_mode stored in the config
    --seed N               override the phase seed (simulation phase_seed or the
                           first training seed)
    --start-s SECONDS      first displayed time (default 0)
    --duration SECONDS     displayed interval; 0 means one orbital period
    --dt SECONDS           simulated seconds per animation frame (default 30)
    --fps N                animation frame rate (default 20)
    --save PATH            write .gif or .mp4 (requires the matching writer)
    --snapshot PATH        write one PNG at --start-s instead of an animation
    --dpi N                PNG/MP4 resolution (default 150)
    --no-show              do not open an interactive window
    --elev ANGLE           camera elevation (default 20)
    --azim ANGLE           camera azimuth (default 30)
    --edge-colors {side,type}
                           colour inter-plane edges by port side (default) or by type
    --marker-size N        scatter size of a satellite (default 22)

The script imports matplotlib lazily and writes only the requested output file.
It does not run the experiment pipeline and does not change any project state.
"""
import argparse
import dataclasses
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=str(ROOT / "configs" / "simulation_n132.json"))
    parser.add_argument("--topology-model", choices=("starlink_physical", "starlink_grid"),
                        default="starlink_physical")
    parser.add_argument("--walker", action="store_true")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--start-s", type=float, default=0.0)
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--dt", type=float, default=30.0)
    parser.add_argument("--fps", type=int, default=20)
    parser.add_argument("--save", default=None)
    parser.add_argument("--snapshot", default=None)
    parser.add_argument("--dpi", type=int, default=150)
    parser.add_argument("--no-show", action="store_true")
    parser.add_argument("--elev", type=float, default=20.0)
    parser.add_argument("--azim", type=float, default=30.0)
    parser.add_argument("--edge-colors", choices=("side", "type"), default="side")
    parser.add_argument("--marker-size", type=float, default=22.0)
    return parser.parse_args(argv)


def load_scene_config(path):
    """Return (orbit, phase_seed, simulation_config_or_None)."""
    from ssn_hops.config import load_config
    from ssn_hops.sim_config import load_sim_config
    try:
        cfg = load_sim_config(path)
        return cfg.orbit, cfg.phase_seed, cfg
    except (ValueError, KeyError):
        cfg = load_config(path)
        return cfg.orbit, cfg.data.train_seeds[0], None


def orbit_circle(radius_km, inclination_deg, raan_rad, points=240):
    """Closed circular orbit in ECI, same formula as Trajectory.positions_km."""
    import numpy as np
    phase = np.linspace(0.0, 2.0 * math.pi, points)
    ci = math.cos(math.radians(inclination_deg))
    si = math.sin(math.radians(inclination_deg))
    co = math.cos(raan_rad)
    so = math.sin(raan_rad)
    cu, su = np.cos(phase), np.sin(phase)
    return (radius_km * (co * cu - so * su * ci),
            radius_km * (so * cu + co * su * ci),
            radius_km * su * si)


def earth_sphere(radius_km, nu=48, nv=24):
    import numpy as np
    u = np.linspace(0.0, 2.0 * math.pi, nu)
    v = np.linspace(0.0, math.pi, nv)
    return (radius_km * np.outer(np.cos(u), np.sin(v)),
            radius_km * np.outer(np.sin(u), np.sin(v)),
            radius_km * np.outer(np.ones_like(u), np.cos(v)))


def main(argv):
    args = parse_args(argv)
    if args.dt <= 0 or args.fps <= 0:
        print("FAIL: --dt and --fps must be positive")
        return 2
    try:
        import matplotlib
        if args.no_show or args.snapshot:
            matplotlib.use("Agg")
        import numpy as np
        import matplotlib.pyplot as plt
        from matplotlib.animation import FuncAnimation, FFMpegWriter, PillowWriter
        from matplotlib.lines import Line2D
        from matplotlib.widgets import Button
        from mpl_toolkits.mplot3d.art3d import Line3DCollection
    except ImportError:
        print("FAIL: matplotlib is required; install the 'plot' extra "
              "(pip install -e \".[plot]\")")
        return 2

    from ssn_hops.gateways import accessible_gateway_ids, gateway_edges, make_gateways
    from ssn_hops.geometry import graph_from_positions, make_trajectory

    try:
        orbit, seed, simulation = load_scene_config(args.config)
    except (OSError, ValueError, KeyError) as exc:
        print("FAIL: cannot load", args.config, "-", exc)
        return 2
    orbit = dataclasses.replace(orbit, topology_model=args.topology_model)
    if args.walker:
        orbit = dataclasses.replace(orbit, phase_mode="walker")
    try:
        orbit.validate()
    except ValueError as exc:
        print("FAIL: invalid orbit configuration -", exc)
        return 2
    if args.seed is not None:
        seed = args.seed
    try:
        trajectory = make_trajectory(orbit, seed)
    except ValueError as exc:
        print("FAIL: invalid phase seed -", exc)
        return 2

    gateways = []
    if simulation is not None and simulation.traffic_mode == "gateway":
        all_gateways = make_gateways(simulation.gateway_count, orbit.earth_radius_km,
                                     simulation.gateway_seed)
        active_ids = accessible_gateway_ids(all_gateways, orbit, trajectory,
                                            simulation.gateway_min_elevation_deg)
        gateways = [gateway for gateway in all_gateways
                    if gateway.gateway_id in active_ids]
        print(f"gateways: {len(gateways)} accessible of {len(all_gateways)} placed "
              f"(min elevation {simulation.gateway_min_elevation_deg:g} deg)")

    duration = args.duration if args.duration > 0 else trajectory.period_s
    frames = max(1, int(math.ceil(duration / args.dt)) + 1)
    n, planes = orbit.n, orbit.planes
    per_plane = n // planes
    radius = orbit.earth_radius_km + orbit.altitude_km
    limit = radius * 1.04

    plane_colors = plt.cm.hsv((np.arange(planes) + 0.5) / planes)
    satellite_plane = np.repeat(np.arange(planes), per_plane)
    intra_color = "#29d398"
    right_color = "#ff9f43"
    left_color = "#4da6ff"

    figure = plt.figure(figsize=(10, 9), facecolor="#0b1020")
    axes = figure.add_subplot(111, projection="3d")
    axes.set_facecolor("#0b1020")
    axes.set_box_aspect((1, 1, 1))
    axes.computed_zorder = False
    axes.view_init(elev=args.elev, azim=args.azim)
    axes.set_xlim(-limit, limit)
    axes.set_ylim(-limit, limit)
    axes.set_zlim(-limit, limit)
    axes.set_xlabel("X, km", color="white", fontsize=8)
    axes.set_ylabel("Y, km", color="white", fontsize=8)
    axes.set_zlabel("Z, km", color="white", fontsize=8)
    axes.tick_params(colors="white", labelsize=7)
    for spine in (axes.xaxis, axes.yaxis, axes.zaxis):
        spine.pane.set_facecolor("#121a2e")
        spine.pane.set_edgecolor("#263452")
    axes.grid(False)

    # Earth sphere and orbital circles are static; their visible front-side parts
    # are updated for the current camera in draw_at.
    ex, ey, ez = earth_sphere(orbit.earth_radius_km)
    axes.plot_surface(ex, ey, ez, color="#2a6fdb", alpha=1.0,
                      linewidth=0, antialiased=False, shade=True, zorder=10)
    orbit_lines, orbit_points = [], []
    for plane in range(planes):
        ox, oy, oz = orbit_circle(radius, orbit.inclination_deg, trajectory.raan_rad[plane])
        line, = axes.plot(ox, oy, oz, color=plane_colors[plane], linewidth=0.7,
                          alpha=0.55, zorder=11)
        orbit_lines.append(line)
        orbit_points.append(np.column_stack((ox, oy, oz)))

    initial = trajectory.positions_km(args.start_s)
    scatter = axes.scatter(initial[:, 0], initial[:, 1], initial[:, 2],
                           s=args.marker_size,
                           c=plane_colors[satellite_plane], edgecolors="white",
                           linewidths=0.25, depthshade=False, zorder=13)
    gateway_points = np.array([gateway.unit * (orbit.earth_radius_km * 1.002)
                               for gateway in gateways]) if gateways else np.empty((0, 3))
    gateway_scatter = None
    if gateways:
        gateway_scatter = axes.scatter(
            gateway_points[:, 0], gateway_points[:, 1], gateway_points[:, 2],
            s=34.0, c="#ffd166", marker="D", edgecolors="black",
            linewidths=0.35, depthshade=False, zorder=14)
    edges = Line3DCollection([[[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]],
                             colors=["none"], linewidths=[0.0], zorder=12)
    axes.add_collection3d(edges)
    title = axes.set_title("", color="white", fontsize=10)
    last_time = {"value": args.start_s}

    def view_vector():
        # Unit vector from the Earth centre towards the camera (orthographic view).
        azimuth = math.radians(axes.azim)
        elevation = math.radians(axes.elev)
        return np.array([math.cos(elevation) * math.cos(azimuth),
                         math.cos(elevation) * math.sin(azimuth),
                         math.sin(elevation)])

    def visible_mask(points, view):
        """False for points hidden behind the opaque Earth sphere."""
        depth = points @ view
        perpendicular2 = np.maximum(np.sum(points * points, axis=1) - depth * depth, 0.0)
        earth2 = orbit.earth_radius_km ** 2
        front = np.sqrt(np.maximum(earth2 - perpendicular2, 0.0))
        hidden = (perpendicular2 < earth2) & (depth < front)
        return ~hidden

    def draw_at(time_s):
        last_time["value"] = time_s
        positions = trajectory.positions_km(time_s)
        adjacency, _, sides = graph_from_positions(
            positions, orbit, time_s=time_s, return_sides=True)
        view = view_vector()
        visible = visible_mask(positions, view)
        for line, points in zip(orbit_lines, orbit_points):
            mask = visible_mask(points, view)
            line.set_data_3d(np.where(mask, points[:, 0], np.nan),
                             np.where(mask, points[:, 1], np.nan),
                             np.where(mask, points[:, 2], np.nan))
        scatter._offsets3d = (positions[:, 0], positions[:, 1], positions[:, 2])
        scatter.set_sizes(np.where(visible, args.marker_size, 0.0))
        gateway_visible = np.zeros(len(gateways), dtype=bool)
        if gateway_scatter is not None:
            gateway_visible = visible_mask(gateway_points, view)
            gateway_scatter.set_sizes(np.where(gateway_visible, 34.0, 0.0))
        rows, columns = np.nonzero(np.triu(adjacency, 1))
        segments, colors, widths = [], [], []
        for u, v in zip(rows, columns):
            if not (visible[u] and visible[v]):
                continue
            segments.append([positions[u], positions[v]])
            if u // per_plane == v // per_plane:
                colors.append(intra_color)
                widths.append(0.7)
            elif args.edge_colors == "side":
                side = sides[u, v] if sides[u, v] != 0 else sides[v, u]
                colors.append(right_color if side > 0 else left_color)
                widths.append(1.0)
            else:
                colors.append("#d8dee9")
                widths.append(0.9)
        if gateways and simulation is not None:
            access, _ = gateway_edges(positions, orbit, gateways,
                                      simulation.gateway_min_elevation_deg)
            for index in range(len(gateways)):
                if not gateway_visible[index]:
                    continue
                for satellite in np.flatnonzero(access[index]):
                    satellite = int(satellite)
                    if not visible[satellite]:
                        continue
                    segments.append([gateway_points[index], positions[satellite]])
                    colors.append("#ffd166")
                    widths.append(0.55)
        if not segments:
            segments = [[[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]]
            colors = ["none"]
            widths = [0.0]
        edges.set_segments(segments)
        edges.set_color(colors)
        edges.set_linewidths(widths)
        title.set_text(f"{args.topology_model} | t = {time_s:7.1f} s | "
                       f"links = {len(segments)} | 4 neighbours per satellite"
                       + (f" | gateways = {len(gateways)}" if gateways else ""))
        return scatter, edges, title

    def redraw_for_view(event):
        # Recompute the opaque-Earth culling after an interactive camera rotation.
        # Ignore clicks on the control buttons/legend.
        if event.inaxes is not axes:
            return
        draw_at(last_time["value"])
        figure.canvas.draw_idle()

    figure.canvas.mpl_connect("button_release_event", redraw_for_view)

    handles = [
        Line2D([0], [0], color=intra_color, lw=1.2, label="intra-plane ISL"),
        Line2D([0], [0], color=right_color, lw=1.2, label="inter-plane, side +1"),
        Line2D([0], [0], color=left_color, lw=1.2, label="inter-plane, side -1"),
        Line2D([0], [0], color="white", marker="o", lw=0, markersize=5,
               markeredgecolor="white", markerfacecolor="gray", label="satellite"),
        Line2D([0], [0], color="#9aa4b2", lw=0.7, alpha=0.7, label="orbit (plane colour)"),
    ]
    if gateways:
        handles.append(Line2D([0], [0], color="#ffd166", marker="D", lw=0,
                              markersize=5, markeredgecolor="black",
                              markerfacecolor="#ffd166", label="ground gateway"))
        handles.append(Line2D([0], [0], color="#ffd166", lw=0.8,
                              label="gateway access"))
    axes.legend(handles=handles, loc="upper left", fontsize=8,
                facecolor="#121a2e", edgecolor="#263452", labelcolor="white")

    show_controls = not args.no_show and not args.snapshot
    figure.subplots_adjust(left=0.02, right=0.98, top=0.94,
                           bottom=0.12 if show_controls else 0.02)
    draw_at(args.start_s)

    if args.snapshot:
        figure.savefig(args.snapshot, dpi=args.dpi, facecolor=figure.get_facecolor())
        print("saved", args.snapshot)
        if not args.no_show:
            plt.show()
        return 0

    state = {"frame": 0, "playing": True}

    def update(_frame_data):
        if not state["playing"]:
            return scatter, edges, title
        frame = state["frame"]
        draw_at(args.start_s + frame * args.dt)
        state["frame"] = (frame + 1) % frames
        return scatter, edges, title

    animation = FuncAnimation(figure, update, frames=frames,
                              interval=1000.0 / args.fps, blit=False,
                              repeat=True)

    control_axes = []
    control_buttons = []

    def add_control(x, label, callback):
        control = figure.add_axes([x, 0.035, 0.12, 0.05])
        button = Button(control, label, color="#1f2a44", hovercolor="#2c3c63")
        button.label.set_color("white")
        button.label.set_fontsize(9)
        button.on_clicked(callback)
        control_axes.append(control)
        control_buttons.append(button)  # keep the widget alive
        return button

    def play(_event):
        # The animation timer is never stopped by the buttons: a mutable flag is
        # more reliable across backends than event_source.start()/stop().
        state["playing"] = True
        status.set_text("идёт")
        figure.canvas.draw_idle()

    def pause(_event):
        state["playing"] = False
        status.set_text("пауза")
        figure.canvas.draw_idle()

    def stop(_event):
        state["playing"] = False
        state["frame"] = 0
        draw_at(args.start_s)
        status.set_text("стоп")
        figure.canvas.draw_idle()

    status = None
    if show_controls:
        add_control(0.30, "Проиграть", play)
        add_control(0.44, "Пауза", pause)
        add_control(0.58, "Стоп", stop)
        status = figure.text(0.73, 0.058, "идёт", color="white", fontsize=9)

        def on_key(event):
            if event.key == " ":
                pause(None) if state["playing"] else play(None)
            elif event.key in ("r", "R", "к", "К"):
                stop(None)

        figure.canvas.mpl_connect("key_press_event", on_key)

    if args.save:
        suffix = Path(args.save).suffix.lower()
        for control in control_axes:
            control.set_visible(False)
        if status is not None:
            status.set_visible(False)
        state["frame"] = 0
        state["playing"] = True
        try:
            if suffix == ".gif":
                animation.save(args.save, writer=PillowWriter(fps=args.fps),
                               dpi=args.dpi)
            elif suffix in (".mp4", ".m4v"):
                animation.save(args.save, writer=FFMpegWriter(fps=args.fps),
                               dpi=args.dpi)
            else:
                print("FAIL: --save must end with .gif, .mp4 or .m4v")
                return 2
        except (OSError, RuntimeError) as exc:
            print("FAIL: cannot save", args.save, "-", exc)
            return 1
        finally:
            for control in control_axes:
                control.set_visible(True)
            if status is not None:
                status.set_visible(True)
        print("saved", args.save)
        state["frame"] = 0
        state["playing"] = True
        if status is not None:
            status.set_text("идёт")
        draw_at(args.start_s)
    if not args.no_show:
        plt.show()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

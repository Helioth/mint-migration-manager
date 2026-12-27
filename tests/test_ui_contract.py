import ast
import re
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
UI=(ROOT/"mint_migration_manager.py").read_text(encoding="utf-8")
ENGINE=(ROOT/"engine.py").read_text(encoding="utf-8")


def method(source,name):
    tree=ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node,ast.FunctionDef) and node.name==name:
            return ast.get_source_segment(source,node) or ""
    return ""


class UserInterfaceContractTests(unittest.TestCase):
    def test_information_paragraphs_are_not_selectable(self):
        self.assertNotIn("label.set_selectable(True)",UI)

    def test_tabs_are_reordered_and_overview_is_removed(self):
        build=method(UI,"_build")
        tabs=[
            'Gtk.Label(label="Create a package")',
            'Gtk.Label(label="Cleanup")',
            'Gtk.Label(label="Information")',
            'Gtk.Label(label="Activity log")',
            'Gtk.Label(label="Version")',
        ]
        positions=[build.index(x) for x in tabs]
        self.assertEqual(positions,sorted(positions))
        self.assertNotIn("Overview",build)
        self.assertNotIn("_build_dashboard",build)

    def test_cleanup_is_second_tab_and_reports_per_program_megabytes(self):
        build = method(UI, "_build")
        tabs = [
            'Gtk.Label(label="Create a package")',
            'Gtk.Label(label="Cleanup")',
            'Gtk.Label(label="Information")',
            'Gtk.Label(label="Activity log")',
            'Gtk.Label(label="Version")',
        ]
        positions = [build.index(label) for label in tabs]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(build.count("append_page("), 5)
        cleanup = method(UI, "_build_cleanup")
        for text in (
            '"Analyse"', '"Clean the selection"', '"Item"', '"Space (MB)"', '"State"',
        ):
            self.assertIn(text, cleanup)
        analyse = method(UI, "analyse_cleanup")
        start = method(UI, "start_cleanup")
        done = method(UI, "_cleanup_done")
        for text in (analyse, start):
            self.assertIn("threading.Thread(target=worker, daemon=True).start()", text)
        self.assertIn("cleanup.analyse(", analyse)
        self.assertNotIn("run_cleanup", analyse)
        self.assertLess(start.index("self._confirm_cleanup(chosen)"), start.index("cleanup.run_cleanup("))
        self.assertIn("selection=chosen, analysis=analysis", start)
        self.assertIn("total_bytes", done)
        self.assertIn("_format_cleaned_megabytes", done)
        self.assertIn("--preset", cleanup)
        self.assertIn("the root profile for the administrator line", cleanup)
        self.assertIn("the root profile", cleanup)
        self.assertNotIn("bleachbit.ini", cleanup)
        self.assertIn("~/.cache/mesa_shader_cache", cleanup)
        self.assertIn("~/.npm/_cacache", cleanup)
        self.assertIn("~/.cache/qtshadercache-*", cleanup)
        self.assertIn("~/.paddlex/temp", cleanup)
        self.assertIn("uninstall --unused", cleanup)
        self.assertIn("--delete-data is ", cleanup)

    def test_cleanup_page_scrolls_only_its_table_and_explanation(self):
        cleanup = method(UI, "_build_cleanup")
        heading = cleanup.index('self._title("How the cleanup works")')
        explanation = cleanup.index("“Analyse” deletes nothing")
        self.assertLess(cleanup.index("self._scroller(self.cleanup_view"), heading)
        self.assertLess(heading, explanation)
        self.assertIn("cleanup_info_view = Gtk.TextView()", cleanup)
        self.assertIn("self._scroller(cleanup_info_view, 90)", cleanup)
        self.assertNotIn("self._scroller(page", cleanup)

    def test_information_and_activity_content_are_in_their_own_tabs(self):
        info=method(UI,"_build_information")
        activity=method(UI,"_build_activity")
        create=method(UI,"_build_backup")
        for text in ("About the migration","Confidentiality",
                     "The package is not encrypted","Restoration"):
            self.assertIn(text.casefold(),info.casefold())
        for text in ("Result and coverage","Activity log",
                     "self.coverage_label","self.log_view"):
            self.assertIn(text,activity)
        self.assertNotIn("coverage_label",create)
        self.assertNotIn("log_view",create)

    def test_tables_are_at_top_of_create_page(self):
        create=method(UI,"_build_backup")
        self.assertLess(
            create.index("left_panel.pack_start(system_scroller"),
            create.index("choose_destination_button"),
        )
        for text in ('"Item"','"Detail"','"Number"','"Size"',
                     "self.system_info_view","self.metrics_view"):
            self.assertIn(text,create)
        self.assertNotIn("Indicator",create)
        self.assertNotIn("plan_model",create)
        self.assertNotIn("plan_view",create)
        self.assertNotIn("Create a smart migration package",create)

    def test_saved_inventory_is_loaded_at_startup_and_first_scan_is_fallback(self):
        self.assertNotIn("Analyse the whole PC",UI)
        self.assertNotIn("scan_button",UI)
        init=method(UI,"__init__")
        load=method(UI,"load_saved_analysis")
        scan=method(UI,"refresh_scan")
        self.assertIn("self.load_saved_analysis()",init)
        self.assertIn("self.inventory_store.load()",load)
        self.assertIn("self.refresh_scan()",load)
        self.assertIn("engine.scan_system(callback)",scan)
        self.assertIn("self.inventory_store.save(report, inventory)",scan)
        update=method(UI,"update_analysis")
        self.assertIn("previous_cache=previous_cache",update)
        self.assertIn("engine.build_migration_inventory",update)

    def test_checkbox_path_uses_fast_memory_summary_without_root_diagnostics_or_sqlite(self):
        toggled=method(UI,"options_changed")
        summary=method(ENGINE,"summarize_migration_inventory")
        self.assertIn("include_root_details=False",toggled)
        self.assertIn("GLib.get_monotonic_time()",method(UI,"_capture_ui_smoke"))
        self.assertIn("self.inventory_cache",toggled)
        self.assertNotIn("InventoryStore",toggled)
        self.assertNotIn("inventory_store",toggled)
        self.assertIn("include_root_details=True",summary)
        self.assertIn("if include_root_details:",summary)
        self.assertNotIn("Path(",summary[:summary.find("if include_root_details:")])

    def test_incremental_analysis_button_date_and_cached_database_are_visible(self):
        create=method(UI,"_build_backup")
        self.assertIn("left_panel.pack_start(system_scroller",create)
        self.assertIn("left_panel.pack_start(self.analysis_update_button",create)
        self.assertIn('add_class("suggested-action")',create)
        self.assertIn("set_size_request(-1, 192)",create)
        self.assertIn("label=\"Update the analysis\"",create)
        self.assertIn('("analysis", "Last analysis")',create)
        self.assertIn('self.system_info_rows["analysis"]',method(UI,"_scan_done"))
        self.assertIn("INVENTORY_DATABASE = STATE_DIR / \"inventory.sqlite3\"",UI)
        self.assertIn("InventoryStore(INVENTORY_DATABASE)",UI)
        self.assertIn("chmod(0o700)",(ROOT/"inventory_store.py").read_text(encoding="utf-8"))
        self.assertIn("chmod(0o600)",(ROOT/"inventory_store.py").read_text(encoding="utf-8"))

    def test_stale_analysis_prompts_update_and_can_chain_package_creation(self):
        start=method(UI,"start_backup")
        update=method(UI,"update_analysis")
        finish=method(UI,"_scan_done")
        create=method(UI,"_begin_backup")
        self.assertIn("self._analysis_updated_this_session",start)
        self.assertIn("Update, then create",start)
        self.assertIn("self.update_analysis(create_after=True)",start)
        self.assertIn("previous_cache = self.inventory_cache",update)
        self.assertIn("self._continue_backup_after_update()",finish)
        self.assertIn("_refresh_destination_space(force=True)",create)
        self.assertIn("required_free_bytes",create)
        self.assertIn("Gtk.ResponseType.YES",start)
        self.assertIn("Gtk.ResponseType.NO",start)

    def test_remote_desktop_agent_is_not_started_by_source_inventory(self):
        init=method(UI,"__init__")
        self.assertNotIn("remote-desktop-commander",init)
        self.assertNotIn("subprocess.Popen",method(UI,"load_saved_analysis"))
        menu=(ROOT/"restore_package_tools.py").read_text(encoding="utf-8")
        self.assertIn("pgrep -af",menu)
        self.assertIn("A Desktop Commander Remote agent seems to be running already",menu)

    def test_all_transfer_categories_are_selected_by_default(self):
        create=method(UI,"_build_backup")
        keys=("personal_data","include_downloads","other_home","theme_assets",
              "local_applications","system_config","docker_images","vm_disks","waydroid_data")
        for key in keys:
            self.assertIn(f'"{key}": Gtk.CheckButton',create)
        self.assertIn("option.set_active(True)",create)

    def test_fixed_rows_zero_when_disabled_and_total_is_present(self):
        create=method(UI,"_build_backup")
        updater=method(UI,"_update_migration_table")
        summary=method(ENGINE,"summarize_migration_inventory")
        self.assertIn('"TOTAL SELECTED"',create)
        self.assertIn("for key in engine.MIGRATION_OPTION_ORDER",updater)
        self.assertIn('enabled = bool(options.get(key, False))',summary)
        self.assertIn("owners = [key for key in active_options if key in item[3]]",summary)
        self.assertIn("inode_owner[item[1]] = owners[-1]",summary)
        self.assertIn('"files": len(paths)',summary)
        self.assertIn('"bytes": group_bytes',summary)
        self.assertIn("inode_owner",summary)

    def test_checkbox_recalculation_is_synchronous_and_memory_only(self):
        toggled=method(UI,"options_changed")
        calls=set()
        for node in ast.walk(ast.parse(toggled)):
            if isinstance(node,ast.Call):
                if isinstance(node.func,ast.Name):
                    calls.add(node.func.id)
                elif isinstance(node.func,ast.Attribute):
                    calls.add(node.func.attr)
        self.assertIn("summarize_migration_inventory",calls)
        forbidden={"Thread","backup_plan","scan_system","walk_inventory",
                   "command","run","Popen","build_migration_inventory"}
        self.assertFalse(forbidden & calls)
        summary=method(ENGINE,"summarize_migration_inventory")
        calls=set()
        for node in ast.walk(ast.parse(summary)):
            if isinstance(node,ast.Call):
                if isinstance(node.func,ast.Name): calls.add(node.func.id)
                elif isinstance(node.func,ast.Attribute): calls.add(node.func.attr)
        self.assertFalse({"backup_roots","walk_inventory","stat","command","which",
                          "benchmark_compression","read_compression_sample"} & calls)

    def test_preview_and_backup_preflight_do_not_benchmark_compression(self):
        plan=method(ENGINE,"backup_plan")
        signature=ast.parse(ENGINE)
        node=next(n for n in ast.walk(signature)
                  if isinstance(n,ast.FunctionDef) and n.name=="backup_plan")
        defaults=list(zip(node.args.args[-len(node.args.defaults):],node.args.defaults))
        self.assertTrue(any(a.arg=="benchmark_compression_estimate"
                            and isinstance(v,ast.Constant) and v.value is False
                            for a,v in defaults))
        self.assertIn("benchmark_compression_estimate=False",method(ENGINE,"create_backup"))
        self.assertIn('required_free_bytes=int(size_breakdown["total_bytes"]*1.25+512*1024*1024)',plan)
        self.assertIn('"estimated_archive_size_human": "Not estimated"',method(ENGINE,"create_backup"))

    def test_create_reuses_the_startup_inventory(self):
        create=method(ENGINE,"create_backup")
        start=method(UI,"_begin_backup")
        self.assertIn("precomputed_report",create)
        self.assertIn("migration_inventory",create)
        self.assertIn("copy.deepcopy(precomputed_report)",create)
        self.assertIn("summarize_migration_inventory(migration_inventory, options)",create)
        self.assertIn("precomputed_report=self.report",start)
        self.assertIn("migration_inventory=self.inventory_cache",start)

    def test_destination_free_space_shares_one_row_and_probes_are_cached(self):
        create=method(UI,"_build_backup")
        refresh=method(UI,"_refresh_destination_space")
        self.assertIn("destrow.pack_start(self.choose_destination_button",create)
        self.assertIn("destrow.pack_start(self.dest_entry",create)
        self.assertIn("destrow.pack_end(self.destination_free_label",create)
        self.assertIn("set_hexpand(True)",create)
        self.assertIn("force or self._destination_space_path != self.destination",refresh)
        self.assertIn("shutil.disk_usage(self.destination).free",refresh)
        self.assertIn("engine.filesystem_type(self.destination)",refresh)
        self.assertIn("_refresh_destination_space(force=True)",method(UI,"choose_destination"))

    def test_progress_overlay_is_inside_track_and_completion_resets_ready(self):
        build=method(UI,"_build")
        busy=method(UI,"_set_busy")
        self.assertIn("progress_overlay = Gtk.Overlay()",build)
        self.assertIn("progress_overlay.add_overlay(self.progress_text)",build)
        self.assertIn("self.progress.set_show_text(False)",build)
        self.assertIn('self.progress_text.set_text(f"{int(fraction * 100)} %")',method(UI,"_progress_update"))
        self.assertIn('status_text = message if busy and message else "Ready"',busy)
        self.assertIn("self.progress.set_fraction(0)",busy)
        self.assertIn('self.progress_text.set_text("")',busy)
        for name in ("_scan_done","_backup_done","_update_done"):
            self.assertIn("self._set_busy(False)",method(UI,name))

    def test_headerbar_is_standard_and_has_no_icon_or_subtitle(self):
        build=method(UI,"_build")
        self.assertIn('title=f"Mint Migration Manager v{APP_VERSION}"',UI)
        self.assertIn('header.props.title = f"Mint Migration Manager v{APP_VERSION}"',build)
        self.assertNotIn("set_icon_from_file",UI)
        self.assertNotIn("header.props.subtitle",build)
        self.assertNotIn("min-height: 54px",UI)
        self.assertNotIn("headerbar .subtitle",UI)

    def test_system_and_data_table_cell_padding_is_consistent(self):
        create=method(UI,"_build_backup")
        for renderer in ("key_renderer","self.system_value_renderer",
                         "metric_name_renderer","count_renderer","size_renderer"):
            self.assertIn(f'{renderer}.set_property("ypad", 3)',create)
        self.assertIn("treeview.overview-table row { padding: 2px 4px; min-height: 28px; }",UI)

    def test_version_tab_uses_uniform_curated_changelog_only(self):
        version_page = method(UI, "_build_maintenance")
        self.assertIn('ROOT / app_update.CHANGELOG', version_page)
        history = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        headings = re.findall(
            r"^## Version (\d+\.\d+\.\d+) — (\d{4}-\d{2}-\d{2})$",
            history, flags=re.M,
        )
        self.assertTrue(headings)
        versions = [tuple(map(int, version.split("."))) for version, _date in headings]
        self.assertEqual(versions, sorted(versions, reverse=True))
        dates = [date for _version, date in headings]
        self.assertEqual(dates, sorted(dates, reverse=True))
        blocks = re.split(r"(?=^## )", history, flags=re.M)[1:]
        for block in blocks:
            lines = [line for line in block.splitlines()[1:] if line.strip()]
            self.assertTrue(lines)
            self.assertTrue(all(line.startswith("- ") for line in lines))


def module_functions(source,*names):
    """Run only the named pure functions (without importing GTK)."""
    tree=ast.parse(source)
    namespace={"re":re}
    for node in tree.body:
        if isinstance(node,ast.FunctionDef) and node.name in names:
            exec(ast.get_source_segment(source,node),namespace)
    return namespace


class VersionTests(unittest.TestCase):
    def test_one_constant_feeds_every_place(self):
        """The number is written once in the code; the history starts with it."""
        from version import APP_VERSION
        history=(ROOT/"CHANGELOG.md").read_text(encoding="utf-8")
        self.assertEqual(re.search(r"^## Version (\S+) —",history,re.M).group(1),APP_VERSION)
        for path in ROOT.glob("*.py"):
            text=path.read_text(encoding="utf-8")
            if path.name!="version.py":
                self.assertNotRegex(text,r"Manager[ /-]v?\d+\.\d+\.\d+",path.name)
                self.assertNotIn(APP_VERSION,text,path.name)


class DisplayedSystemFactsTests(unittest.TestCase):
    def test_gpu_is_read_from_lspci_nn_output(self):
        gpu_from_lspci=module_functions(UI,"gpu_from_lspci")["gpu_from_lspci"]
        lines=[
            "00:02.0 VGA compatible controller [0300]: Intel Corporation Raptor Lake-P [Iris Xe Graphics] [8086:a7a1] (rev 04)",
            "\tSubsystem: Dell Device [1028:0c11]",
            "01:00.0 3D controller [0302]: NVIDIA Corporation AD107M [GeForce RTX 4050 Max-Q / Mobile] [10de:28a1] (rev a1)",
        ]
        self.assertEqual(
            gpu_from_lspci(lines),
            "Intel Corporation Raptor Lake-P [Iris Xe Graphics] + "
            "NVIDIA Corporation AD107M [GeForce RTX 4050 Max-Q / Mobile]",
        )
        self.assertEqual(
            gpu_from_lspci(["00:02.0 VGA compatible controller: Intel Corporation HD Graphics 620 (rev 02)"]),
            "Intel Corporation HD Graphics 620",
        )
        self.assertEqual(gpu_from_lspci(["00:1f.3 Audio device [0403]: Intel"]),"not identified")
        self.assertEqual(gpu_from_lspci(None),"not identified")

    def test_counts_are_grouped_by_thousands(self):
        grouped=module_functions(UI,"grouped")["grouped"]
        self.assertEqual(grouped(45903),"45,903")
        self.assertEqual(grouped(None),"0")
        self.assertEqual(grouped("12"),"12")


if __name__=="__main__":
    unittest.main()

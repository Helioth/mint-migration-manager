#!/usr/bin/python3
"""Mint Migration Manager — detailed inventory and unencrypted migration package."""
from __future__ import annotations
import atexit, contextlib, copy, getpass, hashlib, heapq, json, os, platform, re, shutil, signal, stat, subprocess, sys, tempfile, threading, time
from datetime import datetime
from pathlib import Path

import apt_profile
import open_applications
import privileged_archive
import software_discovery
import system_collector
import system_profile
import restore_assistant
import restore_catalog
import restore_package_tools
from exclusion_policy import (
    ExclusionPolicy, filesystem_of, is_network_filesystem, mount_sources, mounted_filesystems,
    separate_mount_label,
    virtual_environment_packages,
)
from version import APP_VERSION
FAT32_FILESYSTEMS = {"vfat", "fat", "fat32", "msdos", "umsdos"}
HOME = Path.home()

def command(args, timeout=60, binary=False):
    try:
        # A single byte that is not UTF-8 (a file name, a description) must not lose the whole answer.
        p=subprocess.run([str(x) for x in args],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            timeout=timeout,check=False,
            **({} if binary else {"encoding":"utf-8","errors":"replace",
                                  "env":{**os.environ,"LC_ALL":"C.UTF-8"}}))
        return p.returncode,p.stdout,p.stderr
    except subprocess.TimeoutExpired:
        return 1,"",f"no answer within {timeout} s"
    except Exception as exc:
        return 1,"",str(exc)

class BackupCancelled(RuntimeError):
    """The user asked to stop; nothing is left behind and nothing failed."""


class BackupControl:
    """Lets the window stop a creation, whatever step is running."""

    def __init__(self):
        self._cancelled=threading.Event()
        self._lock=threading.Lock()
        self._stoppers=[]
        # Containers stopped for the copy that did not come back, whatever the end of the creation.
        self.containers_to_restart=[]

    @property
    def cancelled(self):
        return self._cancelled.is_set()

    def cancel(self):
        with self._lock:
            self._cancelled.set()
            stoppers=list(self._stoppers)
        for stop in stoppers:
            try: stop()
            except (OSError,ValueError): pass

    def check(self):
        if self.cancelled:
            raise BackupCancelled("Creation cancelled. Nothing was kept in the destination.")

    @contextlib.contextmanager
    def on_cancel(self,stop):
        """Call stop() if the cancellation comes while the block runs."""
        self.check()
        with self._lock:
            self._stoppers.append(stop)
        try:
            yield
        finally:
            with self._lock:
                self._stoppers.remove(stop)

    def run(self,args,**options):
        """Run one long command without time limit; cancelling ends it."""
        self.check()
        try:
            proc=subprocess.Popen([str(x) for x in args],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,text=True,errors="replace",
                                  env={**os.environ,"LC_ALL":"C.UTF-8"},**options)
        except OSError as exc:
            return 1,"",str(exc)
        with self.on_cancel(proc.terminate):
            if self.cancelled:
                proc.terminate()
            out,err=proc.communicate()
        self.check()
        return proc.returncode,out,err


def lines(args,timeout=60):
    rc,out,_=command(args,timeout)
    return [x.strip() for x in out.splitlines() if x.strip()] if rc==0 else []

def apt_available():
    """The software lists and the restore order rely on APT and dpkg."""
    return bool(shutil.which("dpkg-query") and shutil.which("apt-mark"))

def query(failures,what,args,timeout=60,usable=None,required=False):
    """Lines one inventory tool answers, its failure recorded in failures.

    An installed tool that fails, or does not answer, must never look like “nothing is
    installed”. usable(rows) accepts an answer given with an error code (npm lists every package,
    then returns 1 for a detail). A tool that is not installed has nothing to list, unless required.
    """
    rc,out,err=command(args,timeout)
    rows=[x.strip() for x in out.splitlines() if x.strip()]
    if rc==0 or (usable and usable(rows)):
        return rows
    if required or shutil.which(str(args[0])):
        note_failure(failures,what,args[0],err or out or f"code {rc}")
    return []

def note_failure(failures,what,tool,error):
    """Record one unanswered question; the same error of the same tool is written once."""
    error=" ".join(apt_profile.mask_credentials(str(error)).split())[-300:]
    for item in failures:
        if item["tool"]==str(tool) and item["error"]==error:
            if what not in item["what"].split(", "): item["what"]+=", "+what
            return
    failures.append({"what":what,"tool":str(tool),"error":error})

def human_bytes(n):
    n=float(n or 0)
    for unit in ("B","KB","MB","GB","TB"):
        if n<1024 or unit=="TB": return f"{n:,.1f} {unit}"
        n/=1024
    return f"{n:.1f} TB"

def human_duration(seconds):
    seconds = max(0, int(round(float(seconds or 0))))
    if seconds < 60:
        return f"{seconds} s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {sec:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"

COMPRESSION_PROFILES = {
    "standard": {
        "label": "Standard — Zstandard level 3",
        "codec": "zstd", "level": "3", "extension": ".tar.zst",
        "command": ["zstd", "-T4", "-3", "-q", "-c"],
    },
    "high": {
        "label": "High — XZ level 6",
        "codec": "xz", "level": "6", "extension": ".tar.xz",
        "command": ["xz", "-T4", "-6", "-c"],
    },
    "very_high": {
        "label": "Very high — XZ level 9 extreme",
        "codec": "xz", "level": "9e", "extension": ".tar.xz",
        "command": ["xz", "-T1", "-9e", "-c"],
    },
}

COMPRESSION_SAMPLE_LIMIT = 64 * 1024 * 1024
COMPRESSION_SAMPLE_PER_FILE = 512 * 1024
COMPRESSION_SAMPLE_MAX_CANDIDATES = 64
COMPRESSION_SAMPLE_MIN_FILE_BYTES = 4096

def _water_fill(budget, capacities, weights):
    """Split an integer budget in proportion to weights, capped by capacities.

    Whatever a saturated entry cannot absorb is redistributed to the entries
    which still have capacity (water-filling). Entries without weight or
    capacity receive nothing; the result never exceeds budget or a capacity.
    """
    capacities=[max(0,int(value)) for value in capacities]
    weights=[max(0,int(value)) for value in weights]
    allocation=[0]*len(capacities)
    budget=max(0,int(budget))
    active=[index for index,capacity in enumerate(capacities)
            if capacity>0 and weights[index]>0]
    while budget>0 and active:
        total_weight=sum(weights[index] for index in active)
        saturated=[index for index in active
                   if budget*weights[index]>=capacities[index]*total_weight]
        if saturated:
            for index in saturated:
                allocation[index]=capacities[index]
                budget-=capacities[index]
            saturated=set(saturated)
            active=[index for index in active if index not in saturated]
            continue
        shares=[]
        for index in active:
            share,remainder=divmod(budget*weights[index],total_weight)
            allocation[index]=share
            shares.append((remainder,index))
        leftover=budget-sum(allocation[index] for index in active)
        # Largest remainders first, then input order: deterministic rounding.
        for _remainder,index in sorted(shares,key=lambda item:(-item[0],item[1]))[:leftover]:
            allocation[index]+=1
        budget=0
    return allocation

def _sample_window_offset(path,size,chunk_index,span):
    digest=hashlib.blake2b(
        f"{path}|{size}|{chunk_index}".encode("utf-8",errors="surrogatepass"),
        digest_size=8
    ).digest()
    return int.from_bytes(digest,"big") % max(1,span)

def _sample_data_spans(path,logical_size):
    """Return the file ranges actually written by the archive, without reading them.

    For a file archived as GNU sparse, samples are restricted to its data extents;
    holes are never sampled as zero-filled content. Dense files retain one full
    logical span. The extent map is bounded by the number of allocated regions.
    """
    logical_size=max(0,int(logical_size))
    if logical_size<=0:
        return [],0
    try:
        st=Path(path).stat()
        allocated=int(getattr(st,"st_blocks",0) or 0)*512
        if stat.S_ISREG(st.st_mode) and allocated<logical_size*0.90:
            sparse=privileged_archive.sparse_extents(path)
            if sparse is not None:
                _actual_size,extents=sparse
                spans=[(int(offset),int(length)) for offset,length in extents if int(length)>0]
                data_size=sum(length for _offset,length in spans)
                if data_size<logical_size*0.90:
                    return spans,data_size
    except OSError:
        pass
    return [(0,logical_size)],logical_size

def plan_compression_sample(candidates, limit=COMPRESSION_SAMPLE_LIMIT,
                            per_file=COMPRESSION_SAMPLE_PER_FILE,
                            candidate_groups=None, group_weights=None):
    """Plan the deterministic windows read by read_compression_sample(), without I/O.

    Strata are the candidate groups (one per source root); without groups, all
    candidates form one stratum weighted by their total size. Each candidate
    first gets min(per_file, size) bytes. The remaining budget is split between
    strata in proportion to group_weights (bytes really counted in that root),
    capped by what the stratum's candidates can still provide, the excess
    flowing to strata which still have capacity. Inside a stratum the extra is
    spread as evenly as possible between its large files: sizes are never
    weighted twice. A file's target is read through equal windows, one per
    equal slice of the file, at an offset derived from hash(path|size|index):
    windows never overlap, and a fully targeted file is read entirely.
    """
    limit=max(0,int(limit))
    per_file=max(1,int(per_file))
    candidates=list(candidates or ())
    groups=list(candidate_groups) if candidate_groups is not None else None
    if groups is not None and len(groups)!=len(candidates):
        groups=None
    weights_by_group=None
    weights_by_index=None
    if groups is not None and group_weights is not None:
        if isinstance(group_weights,dict):
            weights_by_group=group_weights
        else:
            weights_by_index=list(group_weights)
            if len(weights_by_index)!=len(candidates):
                weights_by_index=None

    entries=[]
    seen_paths=set()
    group_order={}
    for index,item in enumerate(candidates):
        try:
            raw_size,raw_path=item
            size=max(0,int(raw_size))
        except (TypeError,ValueError):
            continue
        path=str(raw_path) if raw_path else ""
        if not size or not path or path in seen_paths:
            continue
        seen_paths.add(path)
        spans,sample_size=_sample_data_spans(path,size)
        if sample_size<=0:
            continue
        group=groups[index] if groups is not None else "all"
        try:
            hash(group)
        except TypeError:
            group=repr(group)
        if group not in group_order:
            group_order[group]={"group":group,"first_index":index,"members":[]}
        group_order[group]["members"].append(len(entries))
        entries.append({"path":path,"size":size,"sample_size":sample_size,
                        "spans":spans,"group":group})

    strata=list(group_order.values())
    for stratum in strata:
        members_size=sum(entries[i]["size"] for i in stratum["members"])
        weight=None
        if weights_by_group is not None and stratum["group"] in weights_by_group:
            weight=weights_by_group[stratum["group"]]
        elif weights_by_index is not None:
            weight=weights_by_index[stratum["first_index"]]
        try:
            weight=members_size if weight is None else max(0,int(weight))
        except (TypeError,ValueError):
            weight=members_size
        stratum["weight"]=weight

    base=[min(per_file,entry["sample_size"]) for entry in entries]
    if sum(base)>limit:
        # Too many candidates for the hard limit: equal share per candidate.
        base=_water_fill(limit,base,[1]*len(base))
    extra_budget=max(0,limit-sum(base))
    stratum_capacity=[sum(entries[i]["sample_size"]-base[i] for i in stratum["members"])
                      for stratum in strata]
    stratum_extra=_water_fill(extra_budget,stratum_capacity,
                              [stratum["weight"] for stratum in strata])

    reads=[]
    summary=[]
    for stratum,extra in zip(strata,stratum_extra):
        members=sorted(stratum["members"],key=lambda i:entries[i]["path"])
        per_member=_water_fill(extra,[entries[i]["sample_size"]-base[i] for i in members],
                               [1]*len(members))
        planned=0
        for i,member_extra in zip(members,per_member):
            entry=entries[i]
            size=entry["size"]
            target=min(entry["sample_size"],base[i]+member_extra)
            if target<=0:
                continue
            spans=entry["spans"]
            span_lengths=[length for _offset,length in spans]
            # Spread the target across real data extents. A window can never
            # cross a hole, even when two extents are adjacent in sample space.
            span_targets=_water_fill(target,span_lengths,span_lengths)
            chunk_index=0
            for (span_offset,span_length),span_target in zip(spans,span_targets):
                if span_target<=0:
                    continue
                windows=-(-span_target//per_file)
                for window_index in range(windows):
                    slice_start=span_length*window_index//windows
                    slice_end=span_length*(window_index+1)//windows
                    length=min(
                        span_target*(window_index+1)//windows-span_target*window_index//windows,
                        slice_end-slice_start,
                    )
                    if length<=0:
                        continue
                    offset=span_offset+slice_start+_sample_window_offset(
                        entry["path"],size,chunk_index,slice_end-slice_start-length+1)
                    reads.append({"path":entry["path"],"size":size,
                                  "sample_size":entry["sample_size"],
                                  "group":stratum["group"],"chunk_index":chunk_index,
                                  "offset":offset,"length":length})
                    planned+=length
                    chunk_index+=1
        summary.append({"group":stratum["group"],"weight_bytes":stratum["weight"],
                        "candidates":len(members),"planned_bytes":planned})
    sparse_entries=sum(bool(entry["spans"] and
                             (len(entry["spans"])>1 or
                              entry["spans"][0]!=(0,entry["size"])))
                       for entry in entries)
    return {"limit":limit,"per_file":per_file,"reads":reads,"groups":summary,
            "sparse_candidates":sparse_entries,
            "planned_bytes":sum(item["length"] for item in reads)}

def read_compression_sample(candidates, limit=COMPRESSION_SAMPLE_LIMIT,
                            per_file=COMPRESSION_SAMPLE_PER_FILE,
                            candidate_groups=None, group_weights=None, report=None):
    """Read the root-stratified, volume-weighted sample planned by plan_compression_sample().

    The returned bytes never exceed limit. When report is a dict, it receives
    the plan summary and the bytes actually read per stratum.
    """
    plan=plan_compression_sample(candidates,limit,per_file,candidate_groups,group_weights)
    limit=plan["limit"]
    sample=bytearray()
    read_by_group={}
    failed_paths=set()
    stream=None
    current_path=None
    try:
        for window in plan["reads"]:
            if len(sample)>=limit:
                break
            path=window["path"]
            if path in failed_paths:
                continue
            if path!=current_path:
                if stream is not None:
                    stream.close()
                    stream=None
                current_path=path
                try:
                    stream=open(path,"rb")
                except OSError:
                    failed_paths.add(path)
                    continue
            try:
                stream.seek(window["offset"])
                chunk=stream.read(min(window["length"],limit-len(sample)))
            except OSError:
                failed_paths.add(path)
                continue
            sample.extend(chunk)
            read_by_group[window["group"]]=read_by_group.get(window["group"],0)+len(chunk)
    finally:
        if stream is not None:
            stream.close()
    if isinstance(report,dict):
        report.clear()
        report.update({
            "limit_bytes":limit,"per_file_bytes":plan["per_file"],
            "planned_bytes":plan["planned_bytes"],"sample_bytes":len(sample),
            "groups_count":len(plan["groups"]),"unreadable_files":len(failed_paths),
            "sparse_candidates":plan["sparse_candidates"],
            "groups":[{**item,"sample_bytes":read_by_group.get(item["group"],0)}
                      for item in plan["groups"]],
        })
    return bytes(sample)

def benchmark_compression(sample, callback=None):
    results = {}
    if not sample:
        sample = (b"Mint Migration Manager fallback sample. " * 16384)
    for index, (key, profile) in enumerate(COMPRESSION_PROFILES.items()):
        binary = profile["command"][0]
        if not shutil.which(binary):
            raise RuntimeError(f"Required compressor missing: {binary}")
        if callback:
            progress(callback, f"Compression benchmark: {profile['label']}…", 0.90 + index * 0.025)
        started = time.perf_counter()
        first = subprocess.run(profile["command"], input=sample, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=120, check=False)
        elapsed = time.perf_counter() - started
        if first.returncode:
            raise RuntimeError(f"Benchmark {profile['label']} impossible: {first.stderr.decode('utf-8','replace')[-500:]}")
        compressed_size = len(first.stdout)
        processed = len(sample)
        runs = 1
        workers = 1
        if key == "standard":
            workers = 4
        if key == "high":
            # The small sample fills only one XZ -6 block for each worker.
            # Four independent streams therefore measure the combined throughput of a -T4 archive.
            from concurrent.futures import ThreadPoolExecutor
            worker_command = ["xz", "-T1", "-6", "-c"]
            started = time.perf_counter()
            processed = 0
            runs = 0
            workers = 4
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(subprocess.run, worker_command, input=sample,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                timeout=120, check=False)
                    for _ in range(workers)
                ]
                for future in futures:
                    measured = future.result()
                    if measured.returncode:
                        raise RuntimeError("Parallel XZ benchmark impossible: " +
                                           measured.stderr.decode("utf-8","replace")[-500:])
            processed = len(sample) * workers
            runs = 1
            elapsed = time.perf_counter() - started
        else:
            while elapsed < 0.85 and runs < 100:
                again = subprocess.run(profile["command"], input=sample, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, timeout=120, check=False)
                if again.returncode:
                    break
                processed += len(sample)
                runs += 1
                elapsed = time.perf_counter() - started
        elapsed = max(elapsed, 0.01)
        results[key] = {
            "label": profile["label"], "codec": profile["codec"], "level": profile["level"],
            "sample_bytes": len(sample), "sample_compressed_bytes": compressed_size,
            "ratio": round(compressed_size / max(1, len(sample)), 4),
            "throughput_bytes_second": round(processed / elapsed),
            "throughput_human": f"{processed / elapsed / (1024 * 1024):.1f} MB/s",
            "benchmark_seconds": round(elapsed, 2), "runs": runs, "workers": workers,
        }
    return results

def parse_docker_size(value):
    match = re.fullmatch(r"\s*([0-9]+(?:[.,][0-9]+)?)\s*([kmgt]?i?b)\s*", str(value).strip(), re.I)
    if not match:
        return 0
    amount = float(match.group(1).replace(",", "."))
    unit = match.group(2).lower()
    base = 1024 if "i" in unit else 1000
    power = {"b": 0, "kb": 1, "kib": 1, "mb": 2, "mib": 2,
             "gb": 3, "gib": 3, "tb": 4, "tib": 4}.get(unit, 0)
    return int(amount * (base ** power))

def docker_payload_estimate(options=None,docker_meta=None):
    options = options or {}
    result = {
        "images_bytes": 0, "volumes_bytes": 0, "images_count": 0,
        "volumes_count": 0, "volume_details": [], "bind_details": [],
    }
    if not options.get("docker_images", False) or not shutil.which("docker"):
        result.update({"total_bytes": 0, "images_human": human_bytes(0),
                       "volumes_human": human_bytes(0), "total_human": human_bytes(0)})
        return result

    # Keep a fallback based on image ls, then prefer Docker's UNIQUE SIZE from
    # system df -v so shared layers are not counted repeatedly across images.
    rc, out, _ = command(["docker", "image", "ls", "--format", "{{.ID}}|{{.Size}}"], 45)
    image_sizes = {}
    if rc == 0:
        for row in out.splitlines():
            fields = row.split("|")
            if len(fields) >= 2 and fields[0] not in image_sizes:
                image_sizes[fields[0]] = parse_docker_size(fields[1])
    result["images_count"] = len(image_sizes)
    result["images_bytes"] = sum(image_sizes.values())

    rc, out, _ = command(["docker", "system", "df", "-v"], 60)
    in_images = False
    in_volumes = False
    unique_image_sizes = {}
    volume_sizes = {}
    if rc == 0:
        for row in out.splitlines():
            stripped = row.strip()
            if stripped.startswith("Images space usage:"):
                in_images, in_volumes = True, False
                continue
            if stripped.startswith("Containers space usage:"):
                in_images = False
            if stripped.startswith("Local Volumes space usage:"):
                in_images, in_volumes = False, True
                continue
            if stripped.startswith("Build cache usage:"):
                in_volumes = False
            fields = stripped.split()
            if in_images and len(fields) >= 8 and fields[0] != "REPOSITORY":
                image_id = fields[2]
                if image_id not in unique_image_sizes:
                    unique_image_sizes[image_id] = parse_docker_size(fields[-2])
            elif in_volumes and len(fields) >= 3 and fields[0] != "VOLUME":
                volume_sizes[fields[0]] = parse_docker_size(fields[-1])

    if unique_image_sizes:
        result["images_bytes"] = sum(unique_image_sizes.values())
        result["images_count"] = len(unique_image_sizes)
    result["volumes_bytes"] = sum(volume_sizes.values())
    result["volumes_count"] = len(volume_sizes)

    # Pair Docker's per-volume used-size report with its real host Mountpoint.
    if docker_meta is not None:
        inspected=docker_meta.get("volume_inspect",[])
    else:
        rc,names_out,_=command(["docker","volume","ls","-q"],45)
        names=[name.strip() for name in names_out.splitlines() if name.strip()] if rc==0 else []
        inspected=[]
        if names:
            rc,inspect_out,_=command(["docker","volume","inspect",*names],45)
            if rc==0:
                try: inspected=json.loads(inspect_out)
                except (TypeError,ValueError): inspected=[]
    for item in inspected if isinstance(inspected,list) else []:
        name=str(item.get("Name",""))
        mountpoint=str(item.get("Mountpoint",""))
        result["volume_details"].append({
            "name":name,"mountpoint":mountpoint,
            "bytes":int(volume_sizes.get(name,0) or 0),
        })

    # Keep Docker bind sources distinct when they are separate archive roots.
    for container in (docker_meta or {}).get("container_inspect",[]):
        for mount in container.get("Mounts",[]):
            if mount.get("Type")=="bind" and mount.get("Source"):
                result["bind_details"].append({
                    "source":str(mount["Source"]),
                    "destination":str(mount.get("Destination","")),
                    "container":str(container.get("Name","")).lstrip("/"),
                })

    result["total_bytes"] = result["images_bytes"] + result["volumes_bytes"]
    result["images_human"] = human_bytes(result["images_bytes"])
    result["volumes_human"] = human_bytes(result["volumes_bytes"])
    result["total_human"] = human_bytes(result["total_bytes"])
    return result

def estimate_compression(stats, benchmark, docker_bytes=0):
    source_bytes = int(stats["bytes"])
    # Root-only bytes sized from metadata (e.g. VM disks in a 0711 directory)
    # never reached the compression sample: assume no compression (ratio 1.0).
    unobserved_bytes = min(max(0, int(stats.get("unobserved_bytes", 0) or 0)), max(0, source_bytes))
    observed_bytes = source_bytes - unobserved_bytes
    unobserved_ratio = 1.0
    if isinstance(docker_bytes, dict):
        docker_images = int(docker_bytes.get("images_bytes", 0))
        docker_volumes = int(docker_bytes.get("volumes_bytes", 0))
    else:
        # Backward-compatible numeric argument: treat it as volume-like data.
        docker_images = 0
        docker_volumes = int(docker_bytes or 0)
    docker_bytes = docker_images + docker_volumes
    total_bytes = source_bytes + docker_bytes
    files = int(stats["files"])
    directories = int(stats["directories"])
    metadata_bytes = (files + directories) * 256
    estimates = {}
    for key, measured in benchmark.items():
        ratio = float(measured["ratio"])
        throughput = max(1, int(measured["throughput_bytes_second"]))
        # docker save stores image layers with little benefit from recompression.
        # Reserve 105 % of the reported image size and use the measured sample ratio for volume files.
        docker_archive_bytes = docker_images * 1.05 + docker_volumes * ratio
        estimated = int(observed_bytes * ratio + unobserved_bytes * unobserved_ratio
                        + docker_archive_bytes + metadata_bytes * 0.22 + 16 * 1024 * 1024)
        estimated = max(estimated, 1)
        duration = total_bytes / throughput + files * 0.00015
        required = int(estimated * 1.25 + 512 * 1024 * 1024)
        estimates[key] = {
            "archive_bytes": estimated, "archive_human": human_bytes(estimated),
            "estimated_seconds": round(duration),
            "estimated_duration": human_duration(duration),
            "throughput_bytes_second": throughput,
            "throughput_human": measured["throughput_human"],
            "ratio": measured["ratio"], "required_free_bytes": required,
            "required_free_human": human_bytes(required),
            "codec": measured["codec"], "level": measured["level"],
            "label": measured["label"],
            "observed_bytes": observed_bytes,
            "unobserved_bytes": unobserved_bytes,
            "unobserved_human": human_bytes(unobserved_bytes),
            "unobserved_ratio": unobserved_ratio,
            "unobserved_assumption": (
                "Bytes without a sample (root-only VM disks measured by metadata, "
                "unreadable Docker volumes estimated by the daemon): counted without compression "
                "(ratio 1.0); the measured ratio applies only to the visible bytes."
                if unobserved_bytes else ""),
            "throughput_uncertain": bool(unobserved_bytes),
            "duration_note": (
                "Duration computed on the total volume; the throughput of the bytes without a sample "
                "was not measured and remains uncertain." if unobserved_bytes else ""),
        }
    return estimates


UNOBSERVED_CALIBRATION_WARNING_PREFIX="Past calibration not applied"

def filesystem_type(path):
    """Return the type of the file system that contains path, or unknown."""
    rc,out,_=command(["findmnt","--noheadings","--output","FSTYPE","--target",str(path)],5)
    values=[line.strip().lower() for line in out.splitlines() if line.strip()]
    return values[-1] if rc==0 and values else "unknown"

def progress(cb,label,fraction):
    if cb:
        try: cb(label,max(0.0,min(1.0,float(fraction))))
        except Exception: pass

def inventory_file_bytes(path,st):
    """Estimate the payload bytes one file adds to the archive, without reading it.

    Regular files keep their logical size, except genuinely sparse files that
    privileged_archive.sparse_extents() will store as GNU sparse members: for
    those only the physical allocation (st_blocks*512) is counted.
    """
    logical=int(st.st_size)
    allocated=int(getattr(st,"st_blocks",0) or 0)*512
    # Same cheap gate as sparse_extents(): avoid opening ordinary files.
    if not stat.S_ISREG(st.st_mode) or logical<=0 or allocated>=logical*0.90:
        return logical
    try:
        # Only open()+lseek(SEEK_DATA/SEEK_HOLE): no file content is read.
        sparse=privileged_archive.sparse_extents(path)
    except OSError:
        return logical
    return allocated if sparse is not None else logical

def _offer_sample_candidate(state,size,path_text):
    """Keep, for one root, the lowest hash ranks (uniform draw) and the 2 largest files."""
    state["eligible"]+=1
    rank=int.from_bytes(hashlib.blake2b(
        f"{path_text}|{size}".encode("utf-8",errors="surrogatepass"),digest_size=8
    ).digest(),"big")
    uniform_item=(-rank,path_text,size)
    uniform=state["uniform"]
    if len(uniform)<COMPRESSION_SAMPLE_MAX_CANDIDATES:
        heapq.heappush(uniform,uniform_item)
    elif uniform_item>uniform[0]:
        heapq.heapreplace(uniform,uniform_item)
    top_item=(size,path_text)
    top=state["top"]
    if len(top)<2:
        heapq.heappush(top,top_item)
    elif top_item>top[0]:
        heapq.heapreplace(top,top_item)

def _select_stratified_candidates(root_states,max_candidates=COMPRESSION_SAMPLE_MAX_CANDIDATES):
    """Pick a small deterministic sample per root: its 1-2 largest files plus a uniform draw.

    Every root holding eligible files gets the same quota (64 roots at most,
    the heaviest ones first), so one root full of small files cannot crowd out
    another root holding a few large files.
    """
    states=[state for state in root_states if state["eligible"]]
    if len(states)>max_candidates:
        states=sorted(states,key=lambda state:(-state["weight"],state["order"]))[:max_candidates]
        states.sort(key=lambda state:state["order"])
    if not states:
        return []
    quota=max(1,max_candidates//len(states))
    top_count=min(2,max(1,quota//2))
    selected=[]
    seen_paths=set()
    for state in states:
        picks=[]
        for size,path_text in sorted(state["top"],reverse=True)[:top_count]:
            if path_text not in seen_paths:
                seen_paths.add(path_text)
                picks.append((size,path_text))
        for negative_rank,path_text,size in sorted(state["uniform"],key=lambda item:(-item[0],item[1])):
            if len(picks)>=quota:
                break
            if path_text in seen_paths:
                continue
            seen_paths.add(path_text)
            picks.append((size,path_text))
        selected.extend((size,path_text,state["group"]) for size,path_text in sorted(picks,key=lambda item:item[1]))
    return selected

def walk_inventory(roots,cb=None,label="Analyse",offset=0.0,span=0.2,sample_candidates=None,
                   known_file_paths=None,sample_groups=None,sample_group_weights=None):
    """Count files/bytes per root and, optionally, select compression sample candidates.

    sample_candidates receives (size, path) pairs; sample_groups, when given, the
    source root of each candidate (same order); sample_group_weights, when a
    dict, the bytes really counted per root after hardlink deduplication (a
    list receives that weight per candidate instead).
    """
    nfiles=ndirs=nbytes=nlinks=ndenied=0
    # Known files (e.g. libvirt disk images) are identified by inode up front,
    # with stat() only: a root-only 0711 directory may refuse enumeration while
    # still allowing stat() on a known path inside it. The caller then learns
    # which known paths the walk really met, and can fall back to metadata for
    # the others.
    known_identities={}
    for raw_known in known_file_paths or ():
        try:
            known_st=os.stat(raw_known)
        except OSError:
            continue
        known_identities.setdefault((known_st.st_dev,known_st.st_ino),[]).append(str(raw_known))
    met_known_identities=set()
    # Hardlinks (and overlapping roots) share one inode: every path still
    # counts as a file, but its bytes are added only once per scan.
    seen_inodes=set()
    def unique_file_bytes(path,st):
        identity=(st.st_dev,st.st_ino)
        if identity in known_identities:
            met_known_identities.add(identity)
        if identity in seen_inodes:
            return 0
        seen_inodes.add(identity)
        return inventory_file_bytes(path,st)
    byroot=[]; exts={}
    policy=home_policy()
    sampling=sample_candidates is not None
    root_states=[]
    group_weights={}
    def offer_candidate(state,path,st,counted):
        # Only regular files whose bytes were counted here (first path of an
        # inode) can be sampled; tiny files are not worth a window.
        if (state is not None and counted>0 and stat.S_ISREG(st.st_mode)
                and st.st_size>=COMPRESSION_SAMPLE_MIN_FILE_BYTES):
            _offer_sample_candidate(state,int(st.st_size),str(path))
    for idx,root in enumerate(roots):
        root=Path(root)
        files=dirs=size=links=denied=0
        sample_state=({"group":str(root),"order":idx,"eligible":0,"uniform":[],"top":[],"weight":0}
                      if sampling else None)
        try:
            if not root.exists():
                continue
            root_is_symlink=root.is_symlink()
            root_is_file=root.is_file()
        except OSError as exc:
            # A protected Docker volume (or another root-owned tree) can raise
            # PermissionError even for Path.exists(). Record it and keep scanning.
            denied=1
            ndenied+=denied
            byroot.append({"path":str(root),"files":0,"directories":0,"bytes":0,
                           "symlinks":0,"unreadable":denied,"error":str(exc)})
            progress(cb,f"{label}: {root} — access refused, path ignored",
                     offset+span*(idx+1)/max(1,len(roots)))
            continue
        if root_is_symlink:
            links += 1
        if root_is_file:
            try:
                root_st=root.stat(); files=1; size=unique_file_bytes(root,root_st)
                offer_candidate(sample_state,root,root_st,size)
            except OSError: denied+=1
        else:
            def onerror(exc):
                nonlocal denied
                denied += 1
            for base,dnames,fnames in os.walk(root,followlinks=False,onerror=onerror):
                dirs+=len(dnames)
                dnames[:]=[d for d in dnames if not policy.reason(os.path.join(base,d))]
                for name in fnames:
                    p=Path(base)/name
                    try:
                        if p.is_symlink(): links+=1; continue
                        st=p.stat(); files+=1
                        counted=unique_file_bytes(p,st); size+=counted
                        offer_candidate(sample_state,p,st,counted)
                        ext=p.suffix.lower() or "[no extension]"
                        exts[ext]=exts.get(ext,0)+1
                    except OSError: denied+=1
        nfiles+=files; ndirs+=dirs; nbytes+=size; nlinks+=links; ndenied+=denied
        byroot.append({"path":str(root),"files":files,"directories":dirs,"bytes":size,
                       "symlinks":links,"unreadable":denied})
        if sample_state is not None:
            group_weights[sample_state["group"]]=group_weights.get(sample_state["group"],0)+size
            root_states.append(sample_state)
        progress(cb,f"{label}: {root} — {files:,} files",
                 offset+span*(idx+1)/max(1,len(roots)))
    if sampling:
        for state in root_states:
            state["weight"]=group_weights.get(state["group"],0)
        selected=_select_stratified_candidates(root_states)
        sample_candidates.clear()
        sample_candidates.extend((size,path_text) for size,path_text,_group in selected)
        if sample_groups is not None:
            sample_groups.clear()
            sample_groups.extend(group for _size,_path,group in selected)
        if isinstance(sample_group_weights,dict):
            sample_group_weights.clear()
            sample_group_weights.update(group_weights)
        elif sample_group_weights is not None:
            sample_group_weights.clear()
            sample_group_weights.extend(group_weights.get(group,0) for _size,_path,group in selected)
    known_scanned=sorted({path for identity in met_known_identities
                          for path in known_identities[identity]})
    return {"files":nfiles,"directories":ndirs,"bytes":nbytes,"symlinks":nlinks,
            "unreadable":ndenied,"by_root":byroot,
            "extensions":dict(sorted(exts.items(),key=lambda kv:kv[1],reverse=True)[:100]),
            "known_file_paths_scanned":known_scanned}


def known_file_metadata_fallback(paths,scanned_paths=()):
    """Size known files (VM disks) that the unprivileged walk could not reach.

    Only stat() is used: no open(), no read. Paths already met by
    walk_inventory() are skipped, hardlinked paths are counted once per inode,
    and a path whose metadata is unavailable is reported in unknown_files
    without inventing any byte count. The byte figure mirrors
    inventory_file_bytes(): a sparse image (allocation below 90 % of its
    logical size) counts st_blocks*512, a dense one its logical size.
    """
    scanned={str(path) for path in scanned_paths or ()}
    processed=set(); seen_identities=set()
    total=files=unknown=0
    measured=[]; unknown_paths=[]
    for raw in paths or ():
        path=str(raw)
        if path in scanned or path in processed:
            continue
        processed.add(path)
        try:
            st=os.stat(path)
        except OSError:
            unknown+=1; unknown_paths.append(path)
            continue
        if not stat.S_ISREG(st.st_mode):
            unknown+=1; unknown_paths.append(path)
            continue
        identity=(st.st_dev,st.st_ino)
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        logical=int(st.st_size)
        allocated=int(getattr(st,"st_blocks",0) or 0)*512
        files+=1
        total+=allocated if 0<logical and allocated<logical*0.90 else logical
        measured.append(path)
    return {"bytes":total,"files":files,"unknown_files":unknown,
            "paths":measured,"unknown_paths":unknown_paths}


def _paths_within_roots(paths,roots):
    """Keep the known paths that one of the archive roots actually covers."""
    resolved_roots=[]
    for root in roots:
        try:
            resolved_roots.append(Path(root).resolve(strict=False))
        except (OSError,RuntimeError):
            resolved_roots.append(Path(root))
    kept=[]
    for raw in paths:
        try:
            resolved=Path(raw).resolve(strict=False)
        except (OSError,RuntimeError):
            resolved=Path(raw)
        if any(resolved==root or root in resolved.parents for root in resolved_roots):
            kept.append(str(raw))
    return kept

def dpkg_inventory(failures=None):
    fmt="-f="+"$"+"{db:Status-Abbrev}\t"+"$"+"{binary:Package}\t"+"$"+"{Version}\t"+"$"+"{Installed-Size}\n"
    rc,out,err=command(["dpkg-query","-W",fmt],90)
    if rc!=0 and failures is not None:
        note_failure(failures,"installed packages (dpkg)","dpkg-query",err or f"code {rc}")
    rows=[]
    if rc==0:
        for row in out.splitlines():
            p=row.split("\t")
            if len(p)>=4 and p[0].startswith("ii"):
                try: installed_size=int(p[3] or 0)*1024
                except ValueError: installed_size=0
                rows.append({"name":p[1],"version":p[2],
                             "installed_size_bytes":installed_size})
    return rows

def package_size_totals(packages,manual_names):
    """Return dpkg and manually installed package sizes in bytes.

    DPKG Installed-Size is recorded in KiB. Architecture variants are grouped
    under their canonical package name for the manual-package subset.
    """
    by_name={}
    total=0
    for item in packages:
        try: size=max(0,int(item.get("installed_size_bytes",0)))
        except (TypeError,ValueError): size=0
        total+=size
        name=str(item.get("name","")).split(":",1)[0]
        if name:
            by_name[name]=by_name.get(name,0)+size
    manual={str(name).split(":",1)[0] for name in manual_names if str(name)}
    manual_total=sum(by_name.get(name,0) for name in manual)
    return {"dpkg_installed_bytes":total,"apt_manual_installed_bytes":manual_total}

def directory_disk_usage(paths):
    """Allocated bytes reported by GNU du for the supplied directories."""
    existing=[]
    for raw in paths:
        path=Path(raw)
        try:
            if path.is_dir(): existing.append(str(path))
        except OSError:
            continue
    if not existing:
        return 0
    rc,out,_=command(["du","-sB1","--",*existing],90)
    total=0
    for line in out.splitlines():
        fields=line.split(None,1)
        if len(fields)==2:
            try: total+=int(fields[0])
            except ValueError: pass
    return total

def allocated_file_bytes(paths):
    """Sum actual allocated disk blocks, deduplicating hardlinks and symlinks."""
    total=0
    seen=set()
    for raw in paths:
        path=Path(raw)
        try:
            resolved=path.resolve(strict=True)
            if not resolved.is_file():
                continue
            st=resolved.stat()
            identity=(st.st_dev,st.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            total+=int(getattr(st,"st_blocks",0))*512
        except OSError:
            continue
    return total

def desktop_apps(roots):
    result=[]
    for root in roots:
        root=Path(root)
        if not root.exists(): continue
        for p in root.rglob("*.desktop"):
            try:
                text=p.read_text(errors="replace")
                name=re.search(r"^Name(?:\[[^]]+\])?=(.*)$",text,re.M)
                exe=re.search(r"^Exec=(.*)$",text,re.M)
                result.append({"path":str(p),"name":name.group(1).strip() if name else p.stem,
                               "exec":exe.group(1).strip() if exe else ""})
            except OSError: pass
    return result

def system_files():
    """Return a short, non-secret reference list, not an inventory of all /etc."""
    candidates=(
        "/etc/hostname","/etc/timezone","/etc/locale.conf",
        "/etc/default/keyboard","/etc/fstab","/etc/hosts",
        "/etc/systemd/timesyncd.conf","/etc/NetworkManager/NetworkManager.conf",
        "/etc/os-release",
    )
    found=[]
    for raw in candidates:
        path=Path(raw)
        try:
            if path.is_file() and not path.is_symlink():
                found.append({"path":str(path),"bytes":path.stat().st_size,
                              "readable":os.access(path,os.R_OK)})
        except OSError:
            continue
    return found


def docker_image_unique_count(rows):
    """Count the Docker images by ID, not by tag (several tags can share one image)."""
    identities=set()
    for row in rows or []:
        fields=str(row).split("\t")
        name=fields[0].strip() if fields else ""
        image_id=fields[2].strip() if len(fields)>2 else ""
        identity=image_id or name
        if identity and name:
            identities.add(identity)
    return len(identities)


def docker_inventory():
    d={"available":shutil.which("docker") is not None,"containers":[],"images":[],
       "volumes":[],"networks":[],"container_inspect":[],"volume_inspect":[],
       "network_inspect":[],"warnings":[],"failures":[]}
    if not d["available"]: return d
    names={"containers":"Docker containers","images":"Docker images",
           "volumes":"Docker volumes","networks":"Docker networks"}
    for key,args in [
        ("containers",["docker","ps","-a","--format","{{.Names}}\t{{.Image}}\t{{.Status}}"]),
        # Keep one representative name, the reported size and the immutable ID.
        # export_docker groups aliases sharing an ID and saves them together.
        ("images",["docker","image","ls","--format","{{.Repository}}:{{.Tag}}\t{{.Size}}\t{{.ID}}"]),
        ("volumes",["docker","volume","ls","-q"]),
        ("networks",["docker","network","ls","--format","{{.Name}}\t{{.Driver}}"])
    ]:
        rc,out,err=command(args,60)
        if rc==0: d[key]=[x.strip() for x in out.splitlines() if x.strip()]
        else:
            d["warnings"].append(err or f"Docker cannot be read: {key}")
            note_failure(d["failures"],names[key],"docker",err or f"code {rc}")
    def inspect(key,args,label,timeout):
        """One inspection. Without it the data of a container is unknown: said, never skipped in silence."""
        rc,out,err=command(args,timeout)
        try:
            if rc==0:
                found=json.loads(out)
                if isinstance(found,list):
                    d[key].extend(found)
                    return
            err=err or "unreadable answer"
        except ValueError:
            err="unreadable answer"
        d["warnings"].append(f"Inspection impossible: {label} ({err.strip()[-300:]})")
        note_failure(d["failures"],label,"docker inspect",err)
    for row in d["containers"]:
        name=row.split("\t",1)[0]
        inspect("container_inspect",["docker","inspect",name],f"Docker container {name}",35)
    for name in d["volumes"]:
        inspect("volume_inspect",["docker","volume","inspect",name],f"Docker volume {name}",25)
    for row in d["networks"]:
        name=str(row).split("\t",1)[0].strip()
        if not name:
            continue
        rc,out,err=command(["docker","network","inspect",name],35)
        if rc==0:
            try: d["network_inspect"].extend(json.loads(out))
            except ValueError:
                d["warnings"].append(f"Invalid inspection of the Docker network {name}.")
        else:
            d["warnings"].append(err or f"The Docker network {name} cannot be inspected.")
    return d

def vm_inventory():
    d={"available":shutil.which("virsh") is not None,"guests":[],"pools":[],
       "storage":[],"domain_xml":[],"pool_xml":[],"disk_files":[],
       "firmware_files":[],"tpm_state_dirs":[],"backing_files":[],
       "backing_chain_checks":[],"warnings":[],"uncopied_disks":[],"connection":"","failures":[]}
    if not d["available"]:
        return d
    import xml.etree.ElementTree as ET
    d["guests"]=query(d["failures"],"virtual machines",["virsh","list","--all","--name"],40)
    d["pools"]=query(d["failures"],"storage pools",["virsh","pool-list","--all","--name"],40)
    d["warnings"]+=[f"Question without an answer ({item['what']}): {item['error']}" for item in d["failures"]]
    rc,uri,_=command(["virsh","uri"],10)
    d["connection"]=uri.strip() if rc==0 else ""
    others=guests_of_other_connection(d["connection"])
    if others:
        d["warnings"].append(
            "Virtual machines of another libvirt connection, not listed: "+", ".join(others))
        note_failure(d["failures"],"virtual machines "+", ".join(others),"virsh",
                     f"they depend on another libvirt connection than {d['connection']}: their "
                     "definitions and their state (running or shut off) are not checked")
    seen_disks=set()
    for guest in d["guests"]:
        if not guest:
            continue
        rc,out,err=command(["virsh","domblklist",guest,"--details"],25)
        if rc==0:
            d["storage"].append({"guest":guest,"block_devices":out})
        else:
            d["warnings"].append(f"List of the disks of {guest} not available: {err}")
        rc,xml_text,err=command(["virsh","dumpxml",guest],30)
        if rc==0 and xml_text.strip():
            d["domain_xml"].append({"name":guest,"xml":xml_text})
            try:
                tree=ET.fromstring(xml_text)
                domain_uuid=(tree.findtext("uuid") or "").strip()
                for disk_node in tree.findall("./devices/disk"):
                    source=disk_node.find("source")
                    target_node=disk_node.find("target")
                    target=str(target_node.get("dev","")) if target_node is not None else ""
                    value=source.get("file") if source is not None else None
                    if source is not None and not value:
                        value=vm_volume_file(disk_node,source)
                        if not value and disk_node.get("device","disk") not in ("cdrom","floppy"):
                            # A partition, a network disk, a logical volume: outside the file copy.
                            place=next((str(source.get(key)) for key in ("dev","name","volume","dir")
                                        if source.get(key)),"location not given")
                            kind=str(disk_node.get("type","unknown"))
                            d["uncopied_disks"].append(
                                {"guest":guest,"target":target,"type":kind,"source":place})
                            d["warnings"].append(
                                f"Disk of {guest} not copied ({target or kind}, type {kind}: {place}): "
                                "it is not a file. Copy it separately, with the tools of the VM.")
                    if value and Path(value).is_absolute():
                        identity=(guest,value)
                        detail={"guest":guest,"path":value,"target":target}
                        # virsh domblkinfo can report the physical allocation even
                        # when the user cannot open/stat the root-owned qcow2 file.
                        if target:
                            rc_info,info_text,info_err=command(
                                ["virsh","domblkinfo",guest,target],25
                            )
                            if rc_info==0:
                                for line in info_text.splitlines():
                                    key,sep,val=line.partition(":")
                                    if not sep:
                                        continue
                                    try:
                                        amount=int(val.strip().split()[0])
                                    except (ValueError,IndexError):
                                        continue
                                    if key.strip().casefold()=="allocation":
                                        detail["allocated_bytes"]=amount
                                    elif key.strip().casefold()=="capacity":
                                        detail["capacity_bytes"]=amount
                                    elif key.strip().casefold()=="physical":
                                        detail["physical_bytes"]=amount
                            else:
                                d["warnings"].append(
                                    f"Allocation of the disk {guest}/{target} cannot be measured with domblkinfo: {info_err}")
                        if identity not in seen_disks:
                            seen_disks.add(identity)
                            d["disk_files"].append(detail)

                        # The domain XML may omit qcow2 backingStore information.
                        # Query qemu-img directly; a permission error is recorded as
                        # "unverified", never interpreted as an empty backing chain.
                        chain_check={
                            "guest":guest,"disk_path":value,"verified":False,
                            "backing_files":[],"method":"qemu-img info --backing-chain",
                        }
                        qemu_img=shutil.which("qemu-img")
                        if not qemu_img:
                            chain_check["status"]="tool-unavailable"
                            chain_check["error"]="qemu-img missing"
                        else:
                            rc_chain,chain_text,chain_err=command(
                                [qemu_img,"info","--backing-chain","--output=json",value],25
                            )
                            if rc_chain==0:
                                try:
                                    parsed=json.loads(chain_text)
                                    chain_rows=parsed if isinstance(parsed,list) else [parsed]
                                    found=[]
                                    references=[]
                                    for chain_row in chain_rows[1:]:
                                        if not isinstance(chain_row,dict):
                                            continue
                                        backing_path=str(chain_row.get("filename",""))
                                        if backing_path:
                                            candidate=Path(backing_path)
                                            if candidate.is_absolute():
                                                normalized=str(candidate.resolve(strict=False))
                                                if normalized not in found:
                                                    found.append(normalized)
                                            else:
                                                references.append(backing_path)
                                    first=chain_rows[0] if chain_rows and isinstance(chain_rows[0],dict) else {}
                                    declared=str(first.get("backing-filename",""))
                                    if declared:
                                        candidate=Path(declared)
                                        if candidate.is_absolute():
                                            normalized=str(candidate.resolve(strict=False))
                                            if normalized not in found:
                                                found.insert(0,normalized)
                                        elif declared not in references:
                                            references.append(declared)
                                    for backing_path in found:
                                        existing=next((
                                            item for item in d["backing_files"]
                                            if item.get("guest")==guest and item.get("path")==backing_path
                                        ),None)
                                        if existing is not None:
                                            existing.update({"source_disk":value,"detected_by":"qemu-img"})
                                        else:
                                            d["backing_files"].append({
                                                "guest":guest,"path":backing_path,
                                                "source_disk":value,"detected_by":"qemu-img",
                                            })
                                    chain_check.update({
                                        "verified":True,"status":"verified",
                                        "backing_files":found,
                                        "backing_references":references,
                                    })
                                except (ValueError,TypeError) as exc:
                                    chain_check["status"]="invalid-output"
                                    chain_check["error"]=str(exc)[:400]
                            else:
                                chain_check["status"]="permission-or-read-error"
                                chain_check["error"]=str(chain_err or chain_text or "qemu-img info failed")[-500:]
                        d["backing_chain_checks"].append(chain_check)
                        if not chain_check["verified"]:
                            d["warnings"].append(
                                f"Backing chain of the disk {guest}/{target or value} not checked: "
                                f"{chain_check.get('error',chain_check['status'])}")
                        try:
                            if not Path(value).is_file():
                                d["warnings"].append(
                                    f"Disk file declared by {guest} missing or impossible to measure; the privileged reader will check it again: {value}")
                        except OSError:
                            d["warnings"].append(
                                f"Disk file declared by {guest} not accessible without privileges; the privileged reader will check it again: {value}")
                nvram=tree.find("./os/nvram")
                nvram_path=(nvram.text or "").strip() if nvram is not None else ""
                if nvram_path and Path(nvram_path).is_absolute():
                    d["firmware_files"].append({
                        "guest":guest,"path":nvram_path,"kind":"uefi-nvram",
                        "template":str(nvram.get("template","")),
                    })
                    if not Path(nvram_path).is_file():
                        d["warnings"].append(
                            f"UEFI NVRAM file of {guest} missing or impossible to measure without privileges: {nvram_path}; the privileged reader will check it again.")
                for tpm in tree.findall("./devices/tpm"):
                    backend=tpm.find("backend")
                    if backend is not None and backend.get("type")=="emulator" and domain_uuid:
                        state_dir=str(Path("/var/lib/libvirt/swtpm")/domain_uuid)
                        d["tpm_state_dirs"].append({
                            "guest":guest,"uuid":domain_uuid,"path":state_dir,
                            "backend":"emulator","version":str(backend.get("version","")),
                        })
                        if not Path(state_dir).is_dir():
                            d["warnings"].append(
                                f"Software TPM state of {guest} missing or impossible to measure without privileges: {state_dir}; the privileged reader will check it again.")
                for source in tree.findall(".//backingStore/source"):
                    value=source.get("file")
                    if value and Path(value).is_absolute():
                        existing=next((
                            item for item in d["backing_files"]
                            if item.get("guest")==guest and item.get("path")==value
                        ),None)
                        if existing is not None:
                            origins=set(str(existing.get("detected_by","")).split("+"))
                            origins.add("domain-xml")
                            existing["detected_by"]="+".join(sorted(x for x in origins if x))
                        else:
                            d["backing_files"].append({
                                "guest":guest,"path":value,"detected_by":"domain-xml",
                            })
                        if not Path(value).is_file():
                            d["warnings"].append(
                                f"Backing file of {guest} missing/not accessible: {value}")
            except ET.ParseError as exc:
                d["warnings"].append(f"Invalid XML of {guest}: {exc}")
        else:
            d["warnings"].append(f"XML definition of {guest} not available: {err}")
    for pool in d["pools"]:
        if not pool:
            continue
        rc,xml_text,err=command(["virsh","pool-dumpxml",pool],30)
        if rc==0 and xml_text.strip():
            d["pool_xml"].append({"name":pool,"xml":xml_text})
        else:
            d["warnings"].append(f"XML definition of the pool {pool} not available: {err}")
    return d


def guests_of_other_connection(connection, home=None, system_folder="/etc/libvirt/qemu"):
    """Names of the guests defined for the libvirt connection virsh does not use by default.

    Read from the definition files alone: asking the other connection would start its service.
    """
    folder=(Path(home or HOME)/".config/libvirt/qemu" if connection.startswith("qemu:///system")
            else Path(system_folder) if connection.startswith("qemu:///session") else None)
    if folder is None:
        return []
    try:
        return sorted(path.stem for path in folder.glob("*.xml"))
    except OSError:
        return []


def vm_volume_file(disk_node, source):
    """File behind a disk given as a volume of a storage pool, or "" (partition, network, unknown)."""
    pool,volume=source.get("pool"),source.get("volume")
    if disk_node.get("type")!="volume" or not pool or not volume:
        return ""
    rc,out,_=command(["virsh","vol-path","--pool",pool,volume],20)
    path=out.strip()
    return path if rc==0 and path.startswith("/") and not path.startswith("/dev/") else ""


def _inside(path, folders):
    """True when path is one of these folders (or files), or lies inside one."""
    return any(path==folder or path.startswith(folder.rstrip("/")+"/") for folder in folders if folder)


def verify_no_unknown_guest_running(vm_meta, roots):
    """Refuse when a guest the analysis does not know runs on a disk about to be copied."""
    if not (isinstance(vm_meta,dict) and vm_meta.get("available")):
        return
    rc,out,err=command(["virsh","list","--name"],20)
    if rc!=0:
        raise RuntimeError("It is impossible to know which virtual machines are running: their disks cannot "
                           f"be copied without risk. {str(err or '').strip()[-300:]}")
    known={str(item.get("guest","")) for key in ("disk_files","firmware_files","tpm_state_dirs","backing_files")
           for item in vm_meta.get(key,[]) if isinstance(item,dict)}
    folders={str(root) for root in roots}|{os.path.realpath(root) for root in roots}
    for guest in (row.strip() for row in out.splitlines()):
        if not guest or guest in known:
            continue
        rc,disks,_=command(["virsh","domblklist",guest,"--details"],25)
        if rc!=0 or any(_inside(word,folders) for row in disks.splitlines()
                        for word in [row.split(None,3)[-1].strip()] if word.startswith("/")):
            raise RuntimeError(
                f"The VM {guest!r} is running and the analysis does not know it: its disks would be copied "
                "while it changes them. Shut it down, update the analysis, then start the creation again.")


def verify_vm_has_no_saved_memory(vm_meta):
    """Refuse a guest that libvirt put to sleep: “shut off” for virsh, but its memory is kept apart."""
    guests=sorted({str(item.get("guest","")).strip()
                   for key in ("disk_files","firmware_files","tpm_state_dirs","backing_files")
                   for item in (vm_meta or {}).get(key,[]) if isinstance(item,dict)}-{""})
    for guest in guests:
        rc,out,_=command(["virsh","dominfo",guest],20)
        if rc==0 and re.search(r"(?im)^managed save:\s*yes\s*$",out):
            raise RuntimeError(
                f"The VM {guest!r} is suspended: its memory is saved separately, and its disk alone would be "
                "in the state left by a power cut. Start it, shut it down completely, then start the "
                "creation again.")


def verify_vm_disks_quiescent(vm_meta, expected_states=None):
    """Fail closed unless each guest owning an archived file disk is powered off."""
    vm_meta = vm_meta if isinstance(vm_meta, dict) else {}
    vm_file_groups=("disk_files","firmware_files","tpm_state_dirs","backing_files")
    guests = sorted({
        str(item.get("guest", "")).strip()
        for key in vm_file_groups
        for item in vm_meta.get(key, [])
        if isinstance(item, dict) and str(item.get("guest", "")).strip()
    })
    expected_states = expected_states or {}
    states = {}
    for guest in guests:
        rc, out, err = command(["virsh", "domstate", guest], 20)
        state = " ".join(str(out or "").split()).strip()
        if rc != 0 or not state:
            raise RuntimeError(
                f"The state of the VM {guest!r} cannot be checked before its disk is archived. "
                f"Backup refused for safety. {str(err or '')[-500:]}"
            )
        if state.casefold() not in {"shut off", "shutoff"}:
            raise RuntimeError(
                f"The VM {guest!r} is in the state “{state}”. "
                "Shut it down completely (virsh shutdown), wait for “shut off”, then start "
                "the backup again. Copying an active qcow2 disk without a consistent snapshot may "
                "produce a corrupted image."
            )
        expected = expected_states.get(guest)
        if expected and str(expected).casefold() not in {"shut off", "shutoff"}:
            raise RuntimeError(
                f"The VM {guest!r} was not shut off at the start of the archive "
                f"(expected state: {expected!r})."
            )
        states[guest] = state
    return states


def verify_vm_archive_state_unchanged(vm_meta, expected_states):
    """Ensure no guest was started while its file-backed disks were being copied."""
    current = verify_vm_disks_quiescent(vm_meta, expected_states=expected_states)
    changed = {
        guest: (expected_states.get(guest), state)
        for guest, state in current.items()
        if str(expected_states.get(guest, "")).casefold() != state.casefold()
    }
    if changed:
        raise RuntimeError(
            "The state of a VM changed during the creation of the archive: "
            + ", ".join(
                f"{guest}: {before!r} → {after!r}"
                for guest, (before, after) in changed.items()
            )
            + ". The package is refused, to avoid an inconsistent copy."
        )
    return current

def scan_system(callback=None):
    started=time.time()
    failures=[]
    # Sized by du in the background, during the scan and the measure of the home.
    timeshift=timeshift_snapshots(wait=False)
    progress(callback,"1/7 — Identifying the system, hardware, disks and services…",0.03)
    release={}
    try:
        for row in Path("/etc/os-release").read_text().splitlines():
            if "=" in row:
                k,v=row.split("=",1); release[k]=v.strip().strip('"')
    except OSError: pass
    system={
        "distribution":release.get("PRETTY_NAME",platform.platform()),
        "version":release.get("VERSION_ID",""),"codename":release.get("VERSION_CODENAME",""),
        "kernel":platform.release(),"architecture":platform.machine(),"hostname":platform.node(),
        "cpu":lines(["lscpu"],20),"memory":lines(["free","-b"],10),
        "gpu_pci":lines(["lspci","-nnk"],30),
        "block_devices":lines(["lsblk","-J","-o","NAME,SIZE,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINTS,MODEL"],25),
        "mounts":lines(["findmnt","-J"],25),
        "wine_version":lines(["wine","--version"],10),
        "services_enabled":query(failures,"enabled services",
                                 ["systemctl","list-unit-files","--state=enabled","--no-legend"],45),
        "services_running":lines(["systemctl","list-units","--type=service","--state=running","--no-legend"],45),
        "systemd_timers":lines(["systemctl","list-timers","--all","--no-legend"],35),
        "user_services":lines(["systemctl","--user","list-unit-files","--state=enabled","--no-legend"],35),
        "services_masked":lines(["systemctl","list-unit-files","--state=masked","--no-legend"],45),
        "groups":(lines(["id","-nG"],10) or [""])[0].split(),
        "user_crontab":lines(["bash","-lc","crontab -l 2>/dev/null"],10),
        "snap":query(failures,"Snap packages",["snap","list"],35),"uptime":lines(["uptime","-p"],5)
    }
    progress(callback,"2/7 — Listing the packages and the development tools…",0.15)
    dpkg=dpkg_inventory(failures)
    apt=query(failures,"chosen APT packages (apt-mark)",["apt-mark","showmanual"],90,required=True)
    package_sizes=package_size_totals(dpkg,apt)
    # Asking APT where each package comes from takes seconds: done meanwhile.
    apt_details={}
    def read_origins():
        try: apt_details.update(apt_profile.capture(apt))
        except Exception as exc: apt_details["error"]=f"{type(exc).__name__}: {exc}"
    apt_worker=threading.Thread(target=read_origins,daemon=True)
    apt_worker.start()
    # Name, address, options: --show-details would ignore --columns and give 12 columns.
    flatpak_remotes=query(failures,"Flatpak repositories",["flatpak","remotes","--columns=name,url,options"],30)
    flatpak=query(failures,"Flatpak applications",
                  ["flatpak","list","--app","--columns=application,version,branch,arch,origin,installation,ref"],50)
    flatpak_size=directory_disk_usage([Path("/var/lib/flatpak"),HOME/".local/share/flatpak"])
    rc,pipx_text,pipx_error=command(["pipx","list","--json"],35)
    # One broken environment gives code 1 with the full list: what was answered is kept, and said.
    try: pipx=json.loads(pipx_text).get("venvs",{})
    except (ValueError,AttributeError): pipx={}
    if (rc!=0 or not pipx_text.strip()) and shutil.which("pipx"):
        note_failure(failures,"pipx environments","pipx",pipx_error or f"code {rc}")
    pip=query(failures,"global Python packages",["python3","-m","pip","list","--format=freeze"],75)
    failures[:]=[item for item in failures if "No module named pip" not in item["error"]]
    npm=query(failures,"global npm packages",["npm","list","-g","--depth=0"],60,
              usable=lambda rows:any("── " in row or "-- " in row for row in rows))
    cargo=query(failures,"Cargo tools",["cargo","install","--list"],60)
    vscode=query(failures,"VS Code extensions",["code","--list-extensions","--show-versions"],45)
    ollama_found=ollama_inventory()
    ollama=ollama_found["rows"]
    docker=docker_inventory(); vm=vm_inventory()
    failures+=docker.get("failures",[])+vm.get("failures",[])
    progress(callback,"3/7 — Analysing the system and user configurations…",0.29)
    sysfiles=system_files()
    config_candidates=[
        HOME/".config/dconf/user",HOME/".config/cinnamon",HOME/".config/nemo",
        HOME/".config/gtk-3.0",HOME/".themes",HOME/".icons",
        HOME/".local/share/fonts",HOME/".local/share/cinnamon/applets",
        HOME/".local/share/cinnamon/extensions",HOME/".local/share/nemo/actions",
        HOME/".local/share/applications",HOME/"Applications",
    ]
    configs=[{"path":str(p),"exists":p.exists(),"type":"directory" if p.is_dir() else "file"} for p in config_candidates]
    launchers=desktop_apps([HOME/".local/share/applications",Path("/usr/share/applications"),Path("/opt")])
    vm_disk_bytes=allocated_file_bytes([item["path"] for item in vm.get("disk_files",[])])
    vm_disk_bytes=max(
        vm_disk_bytes,
        sum(max(0,int(item.get("allocated_bytes",0) or 0))
            for item in vm.get("disk_files",[]) if isinstance(item,dict))
    )
    progress(callback,"4/7 — Preparing the migration profile and the resources that can be selected…",0.42)
    # Physical data traversal is performed exactly once by
    # build_migration_inventory() after this software/system discovery.
    home_stats={"files":0,"directories":0,"bytes":0,"symlinks":0,"unreadable":0,"by_root":[],"extensions":{}}
    extra_stats={"files":0,"directories":0,"bytes":0,"symlinks":0,"unreadable":0,"by_root":[],"extensions":{}}
    progress(callback,"5/7 — Chosen system references (no system folder is archived as a whole)…",0.62)
    progress(callback,"6/7 — Looking for the local executables and the virtualisation data…",0.83)
    # The software catalog must identify applications, not every executable
    # helper in ~/.local/bin or in toolchains. The final list is derived from
    # confirmed AppImages and explicit local-copy fallbacks only.
    executables=[]
    executables_size=0
    progress(callback,"7/7 — Putting together the results and the coverage of the migration…",0.96)
    summary={
        "dpkg_packages":len(dpkg),"apt_manual_packages":len(apt),"flatpak":len(flatpak),
        "pipx_environments":len(pipx),"pip_global":len(pip),"npm_global":len(npm),
        "cargo_tools":len(cargo),"vscode_extensions":len(vscode),
        "ollama_models":max(0,len(ollama)-1),"docker_containers":len(docker["containers"]),
        "docker_images":docker_image_unique_count(docker["images"]),"docker_volumes":len(docker["volumes"]),
        "virtual_machines":len([x for x in vm["guests"] if x]),
        "desktop_launchers":len(launchers),"local_executables":len(executables),
        "local_executables_size_bytes":executables_size,
        "dpkg_installed_bytes":package_sizes["dpkg_installed_bytes"],
        "apt_manual_installed_bytes":package_sizes["apt_manual_installed_bytes"],
        "flatpak_size_bytes":flatpak_size,
        "vm_disk_allocated_bytes":vm_disk_bytes,
        "home_files":home_stats["files"],"home_size":home_stats["bytes"],
        "extra_files":extra_stats["files"],"extra_size":extra_stats["bytes"],
        "system_files":len(sysfiles),"config_locations":len(configs)
    }
    profile=system_profile.capture_system_profile()
    for problem in profile.pop("_problems",[]):
        note_failure(failures,problem["what"],"dconf",problem["error"])
    software_catalog=software_discovery.discover_software(
        {"apt_manual":apt,"dpkg":dpkg,"flatpak":flatpak,"snap":system["snap"],"pipx":pipx,
         "pip_global":pip,"vscode":vscode,"npm_global":npm,"cargo":cargo,"ollama":ollama,
         "docker_containers":docker["containers"]},
        [],
    )
    apt_worker.join()
    if apt and not apt_details.get("available"):
        note_failure(failures,"origin of the added APT packages","dpkg-query",
                     apt_details.pop("error","no usable answer"))
    apt_profile.annotate_catalog(software_catalog,apt_details)
    executables=[str(item.get("target_path")) for item in software_catalog.get("items",[])
                 if item.get("local_copy_required") and item.get("target_path")]
    executables_size=allocated_file_bytes(executables)
    summary["local_executables"]=len(executables)
    summary["local_executables_size_bytes"]=executables_size
    profile["software_catalog_count"]=len(software_catalog.get("items",[]))
    profile["software_requires_manual_review"]=len(
        software_catalog.get("requires_manual_review",[]))
    report={
        "version":APP_VERSION,"timestamp":datetime.now().astimezone().isoformat(timespec="seconds"),
        "system_profile":profile,"software_catalog":software_catalog,
        "duration_seconds":round(time.time()-started,2),"system":system,"summary":summary,
        "packages":{"dpkg":dpkg,"apt_manual":apt,"apt_profile":apt_details,
                    "flatpak":flatpak,"flatpak_remotes":flatpak_remotes,"pipx":pipx,"pip_global":pip,
                    "npm_global":npm,"cargo":cargo,"vscode":vscode,"ollama":ollama,"snap":system["snap"],
                    "ollama_models":ollama_found["models"],"ollama_folders":ollama_found["folders"],
                    "ollama_modelfiles":ollama_found["modelfiles"],"ollama_source":ollama_found["source"]},
        "timeshift":timeshift,
        "docker":docker,"virtual_machines":vm,"desktop_launchers":launchers,
        "local_executables":executables,"system_reference_files":sysfiles,
        "inventory_failures":failures,"configuration_locations":configs,"home_scan":home_stats,"extra_scan":extra_stats,
        "coverage":{"home_all_hidden_files":True,"credentials_and_keys_included":True,
                    "browser_profiles_included":True,"system_config_reference":True,
                    "root_home":Path("/root").exists(),
                    "opt":Path("/opt").exists(),
                    "usr_local":Path("/usr/local").exists()},
        "warnings":["Package deliberately NOT ENCRYPTED: the selected personal data, profiles and connection settings are kept for reproducibility.",
                    "The whole home folder is taken, except the folders that can be made again; each one is named with its size and the reason in NOT-INCLUDED.md.",
                    "The Cinnamon/Nemo preferences are exported as Dconf text and must be compared with the schemas of the target.",
                    "The applications are installed again from checked sources; only the exceptions among the applications of the user are copied.",
                    "The added or modified files of /etc are copied as a reference in migration/system-config/; they are never applied again automatically."]
    }
    progress(callback,f"Software inventory finished in {report['duration_seconds']:.1f} seconds; measuring the data to be transferred…",0.86)
    return report

def home_policy(raw_roots=()):
    """The exclusion policy shared with the privileged archiver, for this home."""
    return ExclusionPolicy(HOME.resolve(strict=False), raw_roots)


XDG_FOLDERS = {
    "DESKTOP": "Desktop", "DOCUMENTS": "Documents", "DOWNLOAD": "Downloads", "MUSIC": "Music",
    "PICTURES": "Pictures", "VIDEOS": "Videos", "PUBLICSHARE": "Public", "TEMPLATES": "Templates",
}
# Projects, hidden application state and connection material. Everything else
# found in the home belongs to the category “Other items”.
PERSONAL_FOLDERS = (
    "Projects", "Development", "dev", "src", "Applications",
    ".config", ".local/share", ".local/state", ".var/app",
    ".mozilla", ".thunderbird", ".claude",
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".pki",
    ".local/bin",
)
PERSONAL_FILES = (
    ".gitconfig", ".git-credentials", ".gitignore_global",
    ".npmrc", ".pypirc", ".netrc", ".curlrc", ".wgetrc",
    ".smbcredentials", ".my.cnf", ".bashrc", ".profile",
    ".bash_profile", ".zshrc", ".zprofile",
)
THEME_FOLDERS = (
    ".themes", ".icons", ".local/share/fonts",
    ".local/share/cinnamon/applets", ".local/share/cinnamon/desklets",
    ".local/share/cinnamon/extensions", ".local/share/nemo/actions",
)
SYSTEM_CONNECTIONS = (
    "/etc/NetworkManager/system-connections", "/etc/NetworkManager/NetworkManager.conf",
    "/etc/wireguard", "/etc/openvpn", "/etc/ppp",
)
# Their content belongs to an application and is copied without any exclusion.
RAW_OPTIONS = ("docker_images", "vm_disks", "waydroid_data")


def user_folders():
    """{XDG name: real folder}; a folder set to the home itself is ignored."""
    found = {}
    for variable, fallback in XDG_FOLDERS.items():
        value = command(["xdg-user-dir", variable], 5)[1].strip()
        candidate = Path(value).expanduser() if value.startswith("/") else HOME / fallback
        if os.path.normpath(candidate) != os.path.normpath(HOME):
            found[variable] = candidate
    return found


def other_home_entries(policy=None, folders=None):
    """Everything in the home that no other category describes.

    Returns (roots, left_out): left_out holds [path, reason] for the
    regenerable entries and the network shares mounted in the home.
    """
    policy = policy or home_policy()
    folders = user_folders() if folders is None else folders
    claimed = {os.path.normpath(HOME / name) for name in (*PERSONAL_FOLDERS, *PERSONAL_FILES, *THEME_FOLDERS)}
    claimed |= {os.path.normpath(path) for path in folders.values()}
    mounts = mounted_filesystems()
    roots, left_out = [], []

    def expand(folder):
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            roots.append(Path(folder))
            return
        for name in names:
            path = os.path.join(folder, name)
            if path in claimed:
                continue
            try:
                info = os.lstat(path)
            except OSError:
                roots.append(Path(path))
                continue
            real = os.path.join(os.path.realpath(folder), name)
            directory = stat.S_ISDIR(info.st_mode)
            if stat.S_ISSOCK(info.st_mode):
                continue
            reason = policy.reason(real) if directory else policy.file_reason(real)
            if not reason and directory and path in mounts and is_network_filesystem(mounts[path]):
                label,content = separate_mount_label(mounts[path])
                reason = (label if "here" in label else label+" mounted here")+": "+content
            if reason:
                left_out.append([path, reason])
            elif directory and any(item.startswith(path + "/") for item in claimed):
                expand(path)
            else:
                roots.append(Path(path))

    expand(os.path.normpath(HOME))
    return roots, left_out


def collapse_roots(roots, policy):
    """Drop the roots already covered by another one, in both directions.

    A root lying below an excluded folder of its parent stays separate.
    """
    kept = []
    for candidate in roots:
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError):
            resolved = candidate
        if any(resolved == known or (known in resolved.parents and not policy.separated(known, resolved))
               for _original, known in kept):
            continue
        kept = [(original, known) for original, known in kept
                if resolved not in known.parents or policy.separated(resolved, known)]
        kept.append((candidate, resolved))
    return [original for original, _resolved in kept]


def backup_roots(options=None,docker_meta=None,vm_meta=None,software_catalog=None):
    """Build a data-first payload; software and system are reconstructed."""
    options=options or {}
    roots=[]

    def add_existing(raw, include_unreadable=False, include_missing=False):
        candidate=Path(raw).expanduser()
        if include_unreadable:
            # lstat distinguishes absence from permission denial; exists() hides EACCES.
            if not candidate.is_absolute() or ".." in candidate.parts:
                return
            try:
                root_stat=candidate.lstat()
            except FileNotFoundError:
                if include_missing:
                    roots.append(candidate)
                return
            except OSError:
                roots.append(candidate)
                return
            if not stat.S_ISLNK(root_stat.st_mode):
                roots.append(candidate)
            return
        if candidate.exists() or candidate.is_symlink():
            roots.append(candidate)

    folders=(user_folders() if any(options.get(key,default) for key,default in (
        ("personal_data",True),("include_downloads",False),("other_home",True))) else {})
    if options.get("personal_data",True):
        for variable,candidate in folders.items():
            if variable!="DOWNLOAD":
                add_existing(candidate)
        # Connection material deliberately travels with selected personal data
        # for this reproducibility-first migration. The package is unencrypted.
        for relative in (*PERSONAL_FOLDERS,*PERSONAL_FILES):
            add_existing(HOME/relative)
        # System-wide connection profiles only: do not copy /etc wholesale.
        for path in SYSTEM_CONNECTIONS:
            add_existing(path,include_unreadable=True)

    if options.get("include_downloads",False) and folders.get("DOWNLOAD"):
        add_existing(folders["DOWNLOAD"])

    if options.get("other_home",True):
        roots.extend(other_home_entries(folders=folders)[0])

    if options.get("theme_assets",True):
        for relative in THEME_FOLDERS:
            add_existing(HOME/relative)
        profile=options.get("system_profile",{})
        for item in profile.get("wallpaper_assets",[]) if isinstance(profile,dict) else []:
            raw=item if isinstance(item,str) else item.get("source_path","")
            if raw:
                add_existing(raw)

    if options.get("local_applications",True):
        for raw in software_discovery.local_application_roots(software_catalog):
            add_existing(raw)
        for folder in software_discovery.update_scout_folders(HOME).values():
            add_existing(folder)

    if options.get("waydroid_data",False):
        for path in (Path("/var/lib/waydroid"),Path("/etc/waydroid")):
            add_existing(path,include_unreadable=True)

    if options.get("vm_disks",False):
        image_dir=Path("/var/lib/libvirt/images")
        add_existing(image_dir,include_unreadable=True)
        vm_data=vm_meta if vm_meta is not None else vm_inventory()
        for group in ("disk_files","firmware_files","tpm_state_dirs","backing_files"):
            for item in vm_data.get(group,[]):
                candidate=Path(item.get("path",""))
                if candidate.is_absolute():
                    add_existing(candidate,include_unreadable=True,include_missing=True)

    # Docker is opt-in. Its bind roots and named-volume mountpoints are only
    # included when the user explicitly requests a Docker data migration.
    if options.get("docker_images",False):
        docker_meta=docker_meta if docker_meta is not None else docker_inventory()
        bind_sources=set()
        for container in docker_meta.get("container_inspect",[]):
            for mount in container.get("Mounts",[]):
                if mount.get("Type")=="bind" and mount.get("Source"):
                    bind_sources.add(mount["Source"])
        for source in sorted(bind_sources):
            candidate=Path(source)
            try:
                source_mode=candidate.stat().st_mode
                if stat.S_ISSOCK(source_mode) or stat.S_ISCHR(source_mode) or stat.S_ISBLK(source_mode):
                    continue
            except OSError:
                # Keep Docker-reported root-owned/missing paths visible in the
                # plan; export_docker performs the definitive validation.
                pass
            roots.append(candidate)
        volume_infos={item.get("Name"):item for item in docker_meta.get("volume_inspect",[])
                      if item.get("Name")}
        volume_root=Path("/var/lib/docker/volumes")
        for name in docker_meta.get("volumes",[]):
            info=volume_infos.get(name,{})
            candidate=Path(info.get("Mountpoint") or (volume_root/name/"_data"))
            roots.append(candidate)

    for extra in options.get("extra_roots",[]):
        add_existing(Path(extra).expanduser())

    # Collapse overlaps both ways so a selected bind/application root never
    # duplicates a standard data folder or another selected directory.
    return collapse_roots(roots,home_policy())

MIGRATION_OPTION_LABELS = {
    "personal_data": "Personal data and projects",
    "include_downloads": "Downloads",
    "other_home": "Other items of the home folder",
    "theme_assets": "Themes and desktop settings",
    "local_applications": "Local applications without a reliable source",
    "system_config": "System configuration",
    "docker_images": "Docker (images, volumes and mounts)",
    "vm_disks": "Disks of the virtual machines",
    "waydroid_data": "Waydroid data",
}
MIGRATION_OPTION_ORDER = tuple(MIGRATION_OPTION_LABELS)

SYSTEM_FOLDERS = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64", "/opt", "/proc",
                  "/run", "/sbin", "/sys", "/tmp", "/usr", "/var")


def allocated_sizes(paths, timeout=600):
    """Disk space of each path (du, never crossing a mount). Unknown paths are absent."""
    paths = [str(path) for path in paths]
    if not paths:
        return {}
    try:
        done = subprocess.run(
            ["du", "-s", "-x", "-B1", "-0", "--files0-from=-"],
            input=b"".join(os.fsencode(path) + b"\0" for path in paths),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    sizes = {}
    for record in done.stdout.split(b"\0"):
        amount, separator, path = record.partition(b"\t")
        if separator and amount.isdigit():
            sizes[os.fsdecode(path)] = int(amount)
    return sizes


OLLAMA_SERVICE_FILES = ("/etc/systemd/system/ollama.service", "/etc/systemd/system/ollama.service.d",
                        "/lib/systemd/system/ollama.service", "/usr/lib/systemd/system/ollama.service")
OLLAMA_DEFAULT_FOLDERS = ("/usr/share/ollama/.ollama/models", "~/.ollama/models")


def ollama_model_folders(home=None, environ=None, service_files=OLLAMA_SERVICE_FILES,
                         defaults=OLLAMA_DEFAULT_FOLDERS):
    """Folders holding Ollama models: OLLAMA_MODELS (environment or service unit), then the
    system service's folder and the user's. Only folders with a manifests/ subfolder count."""
    environ = os.environ if environ is None else environ
    home = Path(home if home is not None else HOME)
    candidates = [environ.get("OLLAMA_MODELS", "")]
    for entry in service_files:
        path = Path(entry)
        try:
            files = sorted(path.glob("*.conf")) if path.is_dir() else [path]
        except OSError:
            files = []
        for file in files:
            try:
                text = file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            candidates += re.findall(r'OLLAMA_MODELS=([^"\s]+)', text)
    candidates += [str(home) + folder[1:] if folder.startswith("~/") else folder for folder in defaults]
    found = []
    for candidate in candidates:
        if not candidate:
            continue
        real = os.path.realpath(os.path.expanduser(candidate))
        if real not in found and os.path.isdir(os.path.join(real, "manifests")):
            found.append(real)
    return found


def ollama_models_on_disk(folders=None):
    """Models named by the manifests on disk, readable without the Ollama server.

    Each model: its name as “ollama pull” takes it, its size (sum of its layers), its identifier
    (the first 12 characters of the manifest's SHA-256, as “ollama list” shows it), the full
    digest, the weights layer, and the folder. Per folder: number of models and disk space, each
    shared layer counted once."""
    models, per_folder = [], {}
    for base in (ollama_model_folders() if folders is None else folders):
        manifests = Path(base) / "manifests"
        layers_seen, count = {}, 0
        try:
            paths = sorted(manifests.glob("*/*/*/*"))
        except OSError:
            paths = []
        for path in paths:
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
                    continue
                raw = path.read_bytes()
                data = json.loads(raw)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            registry, namespace, model, tag = path.relative_to(manifests).parts
            if registry == "registry.ollama.ai":
                name = f"{model}:{tag}" if namespace == "library" else f"{namespace}/{model}:{tag}"
            else:
                name = f"{registry}/{namespace}/{model}:{tag}"
            size, weights = 0, ""
            for layer in [data.get("config")] + list(data.get("layers") or []):
                if isinstance(layer, dict) and isinstance(layer.get("size"), int) and layer["size"] >= 0:
                    size += layer["size"]
                    layers_seen[str(layer.get("digest", ""))] = layer["size"]
                    if str(layer.get("mediaType", "")).endswith(".model"):
                        weights = str(layer.get("digest", ""))
            digest = hashlib.sha256(raw).hexdigest()
            models.append({"name": name, "bytes": size, "id": digest[:12], "digest": "sha256:" + digest,
                           "weights": weights, "folder": str(base)})
            count += 1
        if count:
            per_folder[str(base)] = {"models": count, "bytes": _ollama_blobs_bytes(base, layers_seen)}
    models.sort(key=lambda model: (model["name"], model["folder"]))
    for model in models:
        model["same_weights_as"] = sorted(other["name"] for other in models if other is not model
                                          and model["weights"] and other["weights"] == model["weights"])
    return {"models": models, "folders": per_folder}


def _ollama_blobs_bytes(base, layers_seen):
    """Disk space of the folder's blobs (downloads in progress included), or, when the blobs
    cannot be listed, the sum of the layers the manifests name, each counted once."""
    total = 0
    try:
        with os.scandir(Path(base) / "blobs") as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_blocks * 512
    except OSError:
        return sum(layers_seen.values())
    return total or sum(layers_seen.values())


def ollama_modelfiles(names, run=None, deadline_seconds=120):
    """Modelfile of each model (“ollama show --modelfile”), when the server answers: enough to
    rebuild with “ollama create” a model made locally, which “ollama pull” cannot find."""
    run = command if run is None else run
    found, started = {}, time.time()
    for name in names:
        if time.time() - started > deadline_seconds:
            break
        rc, out, _ = run(["ollama", "show", "--modelfile", name], 20)
        if rc == 0 and out.strip() and len(out) < 2 * 1024 * 1024:
            found[name] = out
    return found


def ollama_inventory(list_models=None, run=None, folders=None):
    """The models as “ollama list” gives them, or, server stopped or unreachable, as the manifests
    on disk name them; with each model's Modelfile when the server answers."""
    listed = (list_models or (lambda: lines(["ollama", "list"], 50)))()
    disk = ollama_models_on_disk(folders)
    found = {"rows": listed, "models": disk["models"], "folders": disk["folders"],
             "modelfiles": {}, "source": "Ollama server"}
    if len(listed) < 2:
        if disk["models"]:
            found["rows"] = ["NAME\tID\tSIZE\tSOURCE"] + [
                f"{model['name']}\t{model['id']}\t{human_bytes(model['bytes'])}\tread on the disk"
                for model in disk["models"]]
            found["source"] = "manifests read on the disk (Ollama server not reachable)"
        return found
    names = [row.split()[0] for row in listed[1:] if row.split()]
    found["modelfiles"] = ollama_modelfiles(names, run)
    return found


# Timeshift sizes are measured once per run of the program, one du at a time, at the lowest CPU and
# disk priority, and stopped when the window closes.
_TIMESHIFT_LOCK = threading.Lock()
_TIMESHIFT_RECORDS = {}
_TIMESHIFT_RUNNING = set()
_TIMESHIFT_STOPPED = threading.Event()


def _low_priority(command):
    """The command behind nice and ionice when they exist, so that it never slows the user's work."""
    prefix = []
    if shutil.which("nice"):
        prefix += ["nice", "-n", "19"]
    if shutil.which("ionice"):
        prefix += ["ionice", "-c", "3"]
    return prefix + command


def stop_background_measures():
    """Stop the Timeshift du still running, with its whole process group. Called when the window closes."""
    _TIMESHIFT_STOPPED.set()
    with _TIMESHIFT_LOCK:
        running = list(_TIMESHIFT_RUNNING)
    for process in running:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    for process in running:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass


atexit.register(stop_background_measures)


def timeshift_snapshots(folders=("/timeshift", "/run/timeshift/backup/timeshift",
                                 "/run/timeshift/backup/timeshift-btrfs"), timeout=120, wait=True):
    """Timeshift snapshot folders of this system, with their size when du can tell it in time, as
    the user (never as root). Snapshots stay behind: they restore this computer only.

    With wait=False the records come back at once and du fills in their size in the background,
    while the scan and the measure of the home go on; a size not known by then stays unknown.
    A folder already measured in this run keeps its size while its number of snapshots is unchanged,
    and a measure still running is never started twice."""
    found, to_measure = [], []
    with _TIMESHIFT_LOCK:
        for folder in folders:
            snapshots = Path(folder) / "snapshots"
            try:
                count = sum(1 for entry in snapshots.iterdir() if entry.is_dir())
            except OSError:
                continue
            record = _TIMESHIFT_RECORDS.get(folder)
            if record is None or (record["snapshots"] != count and not record.get("running")):
                record = {"path": folder, "snapshots": count, "bytes": None, "partial": False,
                          "measured": False, "running": True}
                _TIMESHIFT_RECORDS[folder] = record
                to_measure.append(record)
            found.append(record)

    def measure():
        for record in to_measure:
            if _TIMESHIFT_STOPPED.is_set():
                record["running"] = False
                continue
            process = None
            try:
                # timeout(1) stops du even if this program is killed before it can stop it.
                process = subprocess.Popen(
                    ["timeout", str(timeout)] + _low_priority(["du", "-s", "-x", "-B1", record["path"]]),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
                with _TIMESHIFT_LOCK:
                    _TIMESHIFT_RUNNING.add(process)
                output, _ = process.communicate(timeout=timeout + 15)
                first = output.split(b"\t", 1)[0]
                if first.isdigit() and not _TIMESHIFT_STOPPED.is_set():
                    record["partial"] = process.returncode != 0
                    record["bytes"] = int(first)
            except (OSError, subprocess.SubprocessError):
                if process is not None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
            finally:
                if process is not None:
                    with _TIMESHIFT_LOCK:
                        _TIMESHIFT_RUNNING.discard(process)
                record["measured"] = True
                record["running"] = False

    if wait:
        measure()
    elif to_measure:
        threading.Thread(target=measure, daemon=True).start()
    return found


def left_behind_on_purpose(report):
    """Ollama models and Timeshift snapshots, named with their size from the scan (no second du):
    the models are downloaded again on the new computer, the snapshots restore this one only."""
    items = []
    for folder, info in sorted(((report.get("packages") or {}).get("ollama_folders") or {}).items()):
        count = info.get("models", 0)
        items.append({"path": folder, "bytes": info.get("bytes"), "groups": [], "taken_by": [], "on_purpose": True,
                      "reason": f"Ollama models: {count} model{'s' if count > 1 else ''}, to be downloaded "
                                "again (list: migration/packages/ollama.txt)"})
    for snapshot in report.get("timeshift") or []:
        count = snapshot.get("snapshots", 0)
        reason = (f"Timeshift snapshots of the old system ({count}): not migrated, they only "
                  "restore this computer")
        if snapshot.get("bytes") is None:
            reason += ("; size not measured (unreadable without root rights)" if snapshot.get("measured")
                       else "; size not measured in time (very large folder)")
        elif snapshot.get("partial"):
            reason += "; minimum size, a part is unreadable without root rights"
        items.append({"path": snapshot["path"], "bytes": snapshot.get("bytes"), "groups": [],
                      "taken_by": [], "on_purpose": True, "reason": reason})
    return items


def _mount_holding(path, sources):
    """Mount point of sources holding path (the longest one)."""
    best = None
    for point in sources:
        if (path == point or path.startswith(point.rstrip("/") + "/")) and (best is None or len(point) > len(best)):
            best = point
    return best


def outside_home_items(software_catalog, mounts=None, sources=None):
    """Data and programs outside the home that the package does not contain.

    Each partition is counted once: its used space goes to the first mount of the
    whole file system. A bind mount or a btrfs subvolume of a partition already counted (the one of
    / or of the home included) is sized with du on the mount itself; a second mount of a whole
    partition already counted is named without a size."""
    items = []
    seen = set()

    def add(path, reason, size=None):
        if path not in seen:
            seen.add(path)
            items.append({"path": path, "reason": reason, "bytes": size, "groups": [], "taken_by": []})

    for item in software_catalog.get("items", []):
        target = str(item.get("target_path", ""))
        if item.get("installer_kind") != "manual_system" or not target.startswith(("/opt/", "/usr/local/")):
            continue
        parts = Path(target).parts
        depth = 3 if target.startswith("/opt/") else 4
        root = str(Path(*parts[:depth]))
        if root in ("/usr/local/bin", "/usr/local/sbin", "/usr/local/lib", "/usr/local/share"):
            root = target
        add(root, "program installed by hand: to be installed again (see SOFTWARE-CATALOG.md)")
    home = str(HOME.resolve(strict=False))
    sources = mount_sources() if sources is None else sources
    counted = {}
    for base in ("/", home):
        holder = _mount_holding(base, sources)
        if holder is not None:
            counted.setdefault(sources[holder][0], holder)
    for point, kind in (mounted_filesystems() if mounts is None else mounts).items():
        if (point in ("/", "/home", home) or home.startswith(point.rstrip("/") + "/")
                or kind in ("fuse.portal", "fuse.gvfsd-fuse")
                or point.startswith(("/boot", "/snap", "/var/", "/run", "/sys", "/proc", "/dev", "/tmp", "/root/"))
                or (point + "/").startswith(home + "/")):
            continue
        if is_network_filesystem(kind):
            add(point, ": ".join(separate_mount_label(kind)))
        elif kind in ("ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "jfs", "ntfs", "ntfs3", "fuseblk",
                      "exfat", "vfat", "zfs"):
            partition, folder = sources.get(point, ("dev:" + point, "/"))
            if partition in counted and folder == "/":
                add(point, f"other disk: same partition as {counted[partition]}, already counted", None)
                continue
            if partition in counted or folder != "/":
                add(point, "separately mounted folder (bind mount or subvolume of a disk): to be copied separately",
                    allocated_sizes([point]).get(point))
                continue
            counted[partition] = point
            try:
                usage = os.statvfs(point)
                used = (usage.f_blocks - usage.f_bfree) * usage.f_frsize
            except OSError:
                used = None
            add(point, "other disk: to be moved to the new computer or copied separately", used)
    try:
        for name in sorted(os.listdir("/home")):
            path = "/home/" + name
            if name != "lost+found" and os.path.isdir(path) and os.path.realpath(path) != home:
                add(path, "other account of this computer")
    except OSError:
        pass
    if os.path.isdir("/root") and home != "/root":
        add("/root", "folder of the administrator: only the files named by fstab are taken")
    for path in ("/srv", "/var/www"):
        try:
            if os.listdir(path):
                add(path, "server data outside the home folder")
        except OSError:
            continue
    return items


def build_migration_inventory(report, callback=None, previous_cache=None):
    """Measure every selectable data root once; retain a compact in-memory file index.

    The GTK checkboxes never walk the filesystem again: they filter this index.
    Compression benchmarking is deliberately absent from this preview path.
    What the package will not contain is listed in the same pass.
    """
    report = report if isinstance(report, dict) else {}
    docker_meta = report.get("docker", {}) if isinstance(report.get("docker"), dict) else {}
    vm_meta = report.get("virtual_machines", {}) if isinstance(report.get("virtual_machines"), dict) else {}
    software_catalog = report.get("software_catalog", {}) if isinstance(report.get("software_catalog"), dict) else {}
    profile = report.get("system_profile", {}) if isinstance(report.get("system_profile"), dict) else {}
    policy = home_policy()
    home_text = str(HOME.resolve(strict=False))
    mounts = mounted_filesystems()

    root_groups = {key: [] for key in MIGRATION_OPTION_ORDER}
    for key in MIGRATION_OPTION_ORDER:
        if key == "system_config":
            continue
        opts = {name: False for name in MIGRATION_OPTION_ORDER}
        opts[key] = True
        opts["system_profile"] = profile
        root_groups[key] = backup_roots(
            opts, docker_meta=docker_meta, vm_meta=vm_meta,
            software_catalog=software_catalog,
        )

    left_out = {}

    def leave_out(path, reason, groups, taken_by=()):
        entry = left_out.setdefault(str(path), {
            "path": str(path), "reason": reason, "bytes": None, "groups": set(), "taken_by": set()})
        entry["groups"].update(groups)
        entry["taken_by"].update(taken_by)

    for path, reason in other_home_entries(policy)[1]:
        leave_out(path, reason, ["other_home"])

    # Resolve aliases and combine identical roots while retaining every option
    # that refers to them. Parent roots are walked once; each file inherits all
    # option groups whose roots contain it.
    memberships = {}
    links = {}
    for key in MIGRATION_OPTION_ORDER:
        for raw in root_groups[key]:
            candidate = Path(raw).expanduser()
            try:
                is_link = candidate.is_symlink()
                resolved = candidate.resolve(strict=False)
            except (OSError, RuntimeError):
                is_link, resolved = False, candidate
            linked_from = ""
            if is_link and key not in RAW_OPTIONS:
                # The link itself is always kept. Its content follows when it is
                # one of the usual folders moved elsewhere on this computer.
                links.setdefault(str(candidate), set()).add(key)
                target = str(resolved)
                inside = target == home_text or target.startswith(home_text + "/")
                if not os.path.exists(target) or target == home_text:
                    continue
                if not inside:
                    if is_network_filesystem(filesystem_of(target, mounts)):
                        leave_out(candidate, f"link to a network share ({target}): its content stays there", [key])
                        continue
                    if any(target == item or target.startswith(item + "/") for item in SYSTEM_FOLDERS):
                        continue
                    if key == "other_home":
                        leave_out(candidate, f"link to another location ({target}): content not copied", [key])
                        continue
                    linked_from = str(candidate)
            entry = memberships.setdefault(str(resolved), {"path": resolved, "groups": set(), "linked_from": ""})
            entry["groups"].add(key)
            entry["linked_from"] = entry["linked_from"] or linked_from

    walk_roots, separate_roots = [], []
    for candidate in sorted((item["path"] for item in memberships.values()),
                            key=lambda item: (len(item.parts), str(item))):
        parents = [root for root in walk_roots if root in candidate.parents]
        if any(not policy.separated(root, candidate) for root in parents):
            continue
        if parents:
            separate_roots.append(str(candidate))
        walk_roots.append(candidate)
    roots_groups = {path: frozenset(entry["groups"]) for path, entry in memberships.items()}
    raw_groups = frozenset(RAW_OPTIONS)

    def groups_for_path(path):
        text = str(path)
        return frozenset(
            key for root, keys in roots_groups.items()
            if text == root or text.startswith(root.rstrip("/") + "/")
            for key in keys
        )

    previous_cache = previous_cache if isinstance(previous_cache, dict) else {}
    previous_entries = {
        str(item[0]): item for item in previous_cache.get("entries", [])
        if isinstance(item, (tuple, list)) and len(item) >= 4
    }
    previous_fingerprints = previous_cache.get("fingerprints", {})
    entries = []
    inode_sizes = {}
    fingerprints = {}
    scanned_paths = set()
    stale_unverified = set()
    incremental = {"new": 0, "changed": 0, "reused": 0, "deleted": 0}
    unreadable_by_group = {key: 0 for key in MIGRATION_OPTION_ORDER}
    unreadable_by_root = {}
    unreadable_roots = set()
    total_roots = max(1, len(walk_roots))

    def mark_unreadable(path, groups=None):
        raw_path = str(path)
        unreadable_by_root[raw_path] = unreadable_by_root.get(raw_path, 0) + 1
        for key in groups if groups is not None else groups_for_path(raw_path):
            unreadable_by_group[key] += 1

    def add_file(path_text, st, groups):
        if not groups:
            return
        identity = (int(st.st_dev), int(st.st_ino))
        fingerprint = (*identity, int(st.st_size), int(st.st_mtime_ns), int(st.st_ctime_ns))
        old_entry = previous_entries.get(path_text)
        if (old_entry and tuple(old_entry[1]) == identity and frozenset(old_entry[3]) == groups
                and tuple(previous_fingerprints.get(path_text, ())) == fingerprint):
            size = int(old_entry[2])
            incremental["reused"] += 1
        else:
            size = int(inventory_file_bytes(path_text, st))
            incremental["changed" if old_entry else "new"] += 1
        inode_sizes.setdefault(identity, size)
        entries.append((path_text, identity, size, groups))
        fingerprints[path_text] = fingerprint
        scanned_paths.add(path_text)

    def walk(root_text, groups, device):
        stack = [(root_text, groups)]
        while stack:
            folder, inherited = stack.pop()
            try:
                with os.scandir(folder) as listing:
                    children = sorted(listing, key=lambda item: item.name)
            except OSError:
                unreadable_roots.add(folder)
                mark_unreadable(folder, inherited)
                continue
            prefix = folder.rstrip("/") + "/"
            descend = []
            for child in children:
                path_text = prefix + child.name
                try:
                    if child.is_symlink():
                        note_external_link(path_text, inherited)
                        continue
                    st = child.stat(follow_symlinks=False)
                except OSError:
                    unreadable_roots.add(folder)
                    mark_unreadable(path_text, inherited)
                    continue
                own = roots_groups.get(path_text)
                child_groups = inherited | own if own else inherited
                if stat.S_ISREG(st.st_mode):
                    if policy.forbidden(path_text):
                        continue
                    reason = policy.file_reason(path_text)
                    if reason and not child_groups & raw_groups:
                        leave_out(path_text, reason, child_groups)
                        continue
                    add_file(path_text, st, child_groups)
                elif stat.S_ISDIR(st.st_mode):
                    if st.st_dev != device:
                        leave_out(path_text, "another file system mounted at this place", child_groups)
                        continue
                    reason = policy.reason(path_text)
                    if reason:
                        kept = child_groups & raw_groups
                        leave_out(path_text, reason, child_groups - raw_groups, kept)
                        if not kept:
                            continue
                        child_groups = kept
                    descend.append((path_text, child_groups))
            stack.extend(reversed(descend))

    def note_external_link(path_text, groups):
        try:
            target = os.path.realpath(path_text)
        except OSError:
            return
        if (target in ("/", home_text) or target.startswith(home_text + "/")
                or any(target == item or target.startswith(item + "/") for item in SYSTEM_FOLDERS)
                or not os.path.exists(target)):
            return
        if any(target == root or target.startswith(root.rstrip("/") + "/") for root in roots_groups):
            return
        leave_out(path_text, f"link to another location ({target}): content not copied", groups)

    for index, root in enumerate(walk_roots):
        root_text = str(root)
        step = 0.86 + 0.12 * (index + 1) / total_roots
        if policy.forbidden(root_text):
            continue
        # lstat() distinguishes a missing path from a selected but inaccessible one.
        try:
            root_stat = os.lstat(root_text)
        except FileNotFoundError:
            # A genuinely absent optional root is not a permission failure.
            continue
        except OSError:
            root_stat = None
        groups = groups_for_path(root_text) if root_text not in separate_roots else roots_groups[root_text]
        if root_stat is not None and stat.S_ISREG(root_stat.st_mode):
            add_file(root_text, root_stat, groups)
        elif root_stat is not None and stat.S_ISDIR(root_stat.st_mode):
            walk(root_text, groups, root_stat.st_dev)
        elif root_stat is None:
            unreadable_roots.add(root_text)
            mark_unreadable(root_text, groups)
            progress(callback, f"Measuring the data: {root} — limited access for the user; "
                               "privileged reading planned", step)
            continue
        progress(callback, f"Measuring the data: root {index + 1}/{len(walk_roots)} — {root}", step)

    # A denied directory makes that part of the previous inventory unverifiable.
    # Keep its last known entries rather than mistaking a permission failure for
    # mass deletion; they are retained as explicitly stale until readable again.
    current_paths = {item[0] for item in entries}
    for old_entry in previous_entries.values():
        old_path = str(old_entry[0])
        if old_path in current_paths or not unreadable_roots:
            continue
        if any(old_path == root or old_path.startswith(root.rstrip("/") + "/") for root in unreadable_roots):
            entries.append(old_entry)
            identity = tuple(old_entry[1])
            inode_sizes.setdefault(identity, int(old_entry[2]))
            if old_path in previous_fingerprints:
                fingerprints[old_path] = tuple(previous_fingerprints[old_path])
            stale_unverified.add(old_path)
            current_paths.add(old_path)
    incremental["deleted"] = len(set(previous_entries) - current_paths)

    # Reuse daemon metadata collected during the initial scan. Images are not
    # filesystem roots: account for their unique export size exactly once.
    docker_estimate = docker_payload_estimate(
        {"docker_images": True}, docker_meta=docker_meta
    )
    docker_estimate["images_bytes"] = int(docker_estimate.get("images_bytes", 0) or 0)
    docker_estimate["images_count"] = int(docker_estimate.get("images_count", 0) or 0)

    # Add stat()-only VM disk files not encountered by the single directory walk.
    vm_paths = [
        str(item.get("path"))
        for group in ("disk_files","firmware_files","backing_files")
        for item in vm_meta.get(group, [])
        if item.get("path")
    ]
    vm_roots = root_groups.get("vm_disks", [])
    covered_vm_paths = _paths_within_roots(vm_paths, vm_roots)
    vm_fallback = known_file_metadata_fallback(
        covered_vm_paths, scanned_paths
    )
    vm_metadata_sizes = {
        str(item.get("path")): max(0,int(item.get("allocated_bytes",0) or 0))
        for item in vm_meta.get("disk_files",[])
        if isinstance(item,dict) and item.get("path")
    }
    vm_metadata_fallback_bytes = 0
    vm_metadata_fallback_files = 0
    for path in vm_fallback.get("unknown_paths",[]):
        amount=vm_metadata_sizes.get(str(path),0)
        if amount>0:
            vm_metadata_fallback_bytes+=amount
            vm_metadata_fallback_files+=1
    vm_fallback["bytes"]+=vm_metadata_fallback_bytes
    vm_fallback["files"]+=vm_metadata_fallback_files
    vm_fallback["unknown_files"]=max(
        0,int(vm_fallback.get("unknown_files",0))-vm_metadata_fallback_files
    )
    extra_bytes = {key: 0 for key in MIGRATION_OPTION_ORDER}
    extra_files = {key: 0 for key in MIGRATION_OPTION_ORDER}
    extra_bytes["vm_disks"] += int(vm_fallback["bytes"])
    extra_files["vm_disks"] += int(vm_fallback["files"])

    # What the administrator helper will add under migration/system-config/.
    # Root-only files are counted as “read with the administrator rights”.
    try:
        reference = system_collector.collect(getpass.getuser(), home_text)
    except Exception as exc:
        reference = {"items": [], "not_copied": [], "unreadable": [], "bytes": 0, "error": str(exc)}
    extra_files["system_config"] = len(reference["items"])
    extra_bytes["system_config"] = int(reference["bytes"])
    unreadable_by_group["system_config"] = len(reference["unreadable"])
    for item in reference["not_copied"]:
        leave_out(item["path"], item["reason"], ["system_config"])
        left_out[item["path"]]["bytes"] = item["bytes"] or None

    # The Docker daemon can supply sizes for a named volume that cannot be
    # traversed by the unprivileged preview. Use only exact unreadable roots
    # with no scanned payload to avoid adding a whole-volume size on top of
    # partially visible data.
    roots_scanned = set(str(x) for x in walk_roots)
    for detail in docker_estimate.get("volume_details", []):
        mount = str(detail.get("mountpoint", ""))
        if (mount in unreadable_roots and mount in roots_scanned
                and not any(path == mount or path.startswith(mount.rstrip("/") + "/")
                            for path in scanned_paths)):
            extra_bytes["docker_images"] += int(detail.get("bytes", 0) or 0)
            unreadable_by_group["docker_images"] += 1
            unreadable_by_root[mount] = unreadable_by_root.get(mount, 0) + 1

    resolved_group_roots = {key: [] for key in MIGRATION_OPTION_ORDER}
    root_is_dir = {}
    linked_from = {}
    for entry in memberships.values():
        root_path = entry["path"]
        root_key = str(root_path)
        for key in entry["groups"]:
            resolved_group_roots[key].append(root_key)
        if entry["linked_from"]:
            linked_from[root_key] = entry["linked_from"]
        try:
            root_is_dir[root_key] = stat.S_ISDIR(root_path.stat().st_mode)
        except OSError:
            root_is_dir[root_key] = False

    progress(callback, "Measuring what will not be included…", 0.985)
    for item in outside_home_items(software_catalog, mounts):
        left_out.setdefault(item["path"], item)
    unsized = [path for path, item in left_out.items()
               if item["bytes"] is None and not os.path.islink(path) and path not in mounts
               and path not in ("/root",)]
    sizes = allocated_sizes(unsized)
    for path, item in left_out.items():
        if item["bytes"] is None and path in sizes:
            item["bytes"] = sizes[path]
        if item["reason"].startswith("Python virtual environment"):
            item["packages"] = virtual_environment_packages(path)
        item["groups"], item["taken_by"] = sorted(item["groups"]), sorted(item["taken_by"])
    for item in left_behind_on_purpose(report):
        left_out[item["path"]] = {**left_out.get(item["path"], {}), **item}

    cache = {
        "entries": entries,
        "inode_sizes": inode_sizes,
        "fingerprints": fingerprints,
        "incremental": incremental,
        "stale_unverified": sorted(stale_unverified),
        "root_groups": resolved_group_roots,
        "separate_roots": separate_roots,
        "links": {path: sorted(groups) for path, groups in links.items()},
        "linked_from": linked_from,
        "left_out": sorted(left_out.values(), key=lambda item: (-(item["bytes"] or 0), item["path"])),
        "root_is_dir": root_is_dir,
        "unreadable": unreadable_by_group,
        "unreadable_by_root": unreadable_by_root,
        "extra_bytes": extra_bytes,
        "extra_files": extra_files,
        "docker_estimate": docker_estimate,
        "docker_meta": docker_meta,
        "vm_meta": vm_meta,
        "software_catalog": software_catalog,
        "system_profile": profile,
    }
    report["migration_inventory_summary"] = summarize_migration_inventory(
        cache, {key: True for key in MIGRATION_OPTION_ORDER}, include_root_details=False
    )
    report["migration_inventory_summary"]["scanned_roots"] = len(walk_roots)
    report["migration_inventory_summary"]["scanned_files"] = len(entries)
    report["migration_inventory_summary"]["incremental"] = dict(incremental)
    report["migration_inventory_summary"]["stale_unverified"] = len(stale_unverified)
    groups = report["migration_inventory_summary"]["groups"]
    home_groups = [groups[key] for key in MIGRATION_OPTION_ORDER
                   if key not in RAW_OPTIONS and key != "system_config"]
    report["home_scan"] = {
        "files": sum(item["files"] for item in home_groups),
        "bytes": sum(item["bytes"] for item in home_groups),
    }
    report.setdefault("summary", {})["home_files"] = report["home_scan"]["files"]
    report["summary"]["home_size"] = report["home_scan"]["bytes"]
    return cache


def not_included(cache, options):
    """What a package created with these options would not contain, largest first."""
    options = options or {}
    active = {key for key in MIGRATION_OPTION_ORDER if options.get(key, False)}
    found = []
    for item in (cache or {}).get("left_out", []):
        groups = set(item.get("groups", []))
        if (groups and not groups & active) or set(item.get("taken_by", [])) & active:
            continue
        found.append({key: item[key] for key in ("path", "reason", "bytes", "packages", "on_purpose") if key in item})
    summary = summarize_migration_inventory(
        cache, {key: True for key in MIGRATION_OPTION_ORDER}, include_root_details=False)
    for key in MIGRATION_OPTION_ORDER:
        if key not in active:
            row = summary["rows"][key]
            found.append({"path": MIGRATION_OPTION_LABELS[key], "category": key,
                          "reason": "unticked category", "bytes": row["bytes"]})
    return sorted(found, key=lambda item: (item.get("category") is None, -(item["bytes"] or 0), item["path"]))


SMALL_ITEM_BYTES = 1024 * 1024


def split_small_not_included(items):
    """The items shown one per line (categories, 1 MB or more, size unknown, Python environments)
    and the small ones grouped by reason, largest group first."""
    shown, groups = [], {}
    for item in items:
        if (item.get("category") or (item.get("bytes") or 0) >= SMALL_ITEM_BYTES
                or not item.get("bytes") or item.get("packages")):
            shown.append(item)
        else:
            group = groups.setdefault(item["reason"], {"reason": item["reason"], "count": 0, "bytes": 0, "items": []})
            group["count"] += 1
            group["bytes"] += item["bytes"]
            group["items"].append(item)
    return shown, sorted(groups.values(), key=lambda group: (-group["bytes"], group["reason"]))


def split_on_purpose(items):
    """The items to look at, and those left behind on purpose (Ollama models downloaded again,
    Timeshift snapshots of the old system), which must not read as missing data."""
    return ([item for item in items if not item.get("on_purpose")],
            [item for item in items if item.get("on_purpose")])


def not_included_totals(items):
    regular, purpose = split_on_purpose(items)
    return {"count": len(regular), "bytes": sum(item.get("bytes") or 0 for item in regular),
            "on_purpose_count": len(purpose), "on_purpose_bytes": sum(item.get("bytes") or 0 for item in purpose)}


def not_included_headline(totals):
    """“Not included: 186 items, 61.3 GB (+ 191.4 GB left on purpose)”: the part left behind on
    purpose is apart, so that the headline does not read as hundreds of gigabytes missing."""
    count = totals["count"]
    text = f"Not included: {count:,} item{'s' if count != 1 else ''}, {human_bytes(totals['bytes'])}"
    if totals.get("on_purpose_count"):
        size = totals.get("on_purpose_bytes") or 0
        text += f" (+ {human_bytes(size)} left on purpose)" if size else " (+ items left on purpose)"
    return text


def small_items_label(count, size=None):
    label = f"{count} small item{'s' if count > 1 else ''}"
    return label if size is None else f"{label}, {human_bytes(size)}"


def not_included_markdown(items, administrator_items=(), profile_changes=(), essential=(), failures=()):
    """Readable version of the list: small items grouped by reason in the table, then each of them
    in its own section, so that the file keeps the full list. essential: chosen data that did not
    arrive in the archive (essential_failures); failures: inventory questions left unanswered."""
    regular, purpose = split_on_purpose(items)
    shown, small = split_small_not_included(regular)

    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", "\\n")

    text = ["# What this package does not contain", "",
            "All the rest of the home folder is in the archive. Each item left out is named here, "
            "with its disk space and the reason.", "", not_included_headline(not_included_totals(items)) + ".", ""]
    if essential:
        text += ["## IMPORTANT: chosen data, missing or damaged in this package", "",
                 "Keep the old computer until this data has been copied in another way, or into a "
                 "new package.", ""]
        text += [f"- {cell(item['what'])} — `{cell(item['path'])}`: {cell(item['error'])}" for item in essential]
        text += [""]
    if failures:
        text += ["## Incomplete inventory", "",
                 "These questions remained without an answer during the analysis: the lists concerned are empty or "
                 "partial, which does not mean that nothing was installed.", ""]
        text += [f"- {cell(item['what'])} ({cell(item['tool'])}): {cell(item['error'])}" for item in failures]
        text += [""]
    if profile_changes:
        text += ["## To be done again: browser or mail databases changed during the copy", "",
                 "These files are in the archive, but the application was changing them during their copy: they "
                 "may be unusable on the new computer (signed out of the web sites, passwords or "
                 "messages lost). Close these applications on the old computer, then create the package again.", ""]
        text += [line.replace("• ", "- ", 1) for line in open_applications.describe(profile_changes)] + [""]
    text += ["| Item | Size | Reason |", "|---|---:|---|"]
    for item in shown:
        size = human_bytes(item["bytes"]) if item.get("bytes") else "not measured"
        text.append(f"| {cell(item['path'])} | {size} | {cell(item['reason'])} |")
    for group in small:
        text.append(f"| {small_items_label(group['count'])} (less than 1 MB each) "
                    f"| {human_bytes(group['bytes'])} | {cell(group['reason'])} |")
    if purpose:
        text += ["", "## Left on purpose", "",
                 "They are not missing: the Ollama models are downloaded again on the new computer, "
                 "the Timeshift snapshots only restore the old one.", "",
                 "| Item | Size | Reason |", "|---|---:|---|"]
        for item in purpose:
            size = human_bytes(item["bytes"]) if item.get("bytes") else "not measured"
            text.append(f"| {cell(item['path'])} | {size} | {cell(item['reason'])} |")
    if small:
        text += ["", "## Small items, by reason", ""]
        for group in small:
            text += [f"### {cell(group['reason'])} — {small_items_label(group['count'], group['bytes'])}", ""]
            text += [f"- `{cell(item['path'])}`: {human_bytes(item['bytes'])}" for item in group["items"]] + [""]
        text.pop()
    environments = [item for item in items if item.get("packages")]
    if environments:
        text += ["", "## Python environments to be created again", "",
                 "Packages found in each environment, to be installed again with `python3 -m venv`, then `pip install`.", ""]
        for item in environments:
            text += [f"- `{item['path']}`: " + ", ".join(item["packages"])]
    if administrator_items:
        text += ["", "## Items reported during the copy", ""]
        text += [f"- `{cell(item['path'])}`: {cell(item['reason'])}" for item in administrator_items]
    return "\n".join(text) + "\n"


def summarize_migration_inventory(cache, options, include_root_details=True):
    """Filter the RAM inventory; optionally build detailed per-root statistics."""
    cache = cache or {}
    options = options or {}
    entries = cache.get("entries", [])
    inode_sizes = cache.get("inode_sizes", {})
    unreadable = cache.get("unreadable", {})
    unreadable_by_root = cache.get("unreadable_by_root", {})
    extra_bytes = cache.get("extra_bytes", {})
    extra_files = cache.get("extra_files", {})

    rows = {}
    active_options = [
        key for key in MIGRATION_OPTION_ORDER if bool(options.get(key, False))
    ]
    # One physical inode belongs to the most specific enabled category.
    # A Docker bind nested under Documents is therefore shown only in Docker,
    # making the table rows additive without changing archive membership.
    inode_owner = {}
    for item in entries:
        owners = [key for key in active_options if key in item[3]]
        if owners:
            inode_owner[item[1]] = owners[-1]

    total_entries = [
        item for item in entries
        if any(key in item[3] for key in active_options)
    ]
    selected_inodes = {item[1] for item in total_entries}

    for key in MIGRATION_OPTION_ORDER:
        enabled = bool(options.get(key, False))
        paths = [
            item for item in entries
            if enabled and inode_owner.get(item[1]) == key
        ]
        group_inodes = {item[1] for item in paths}
        group_bytes = sum(
            int(inode_sizes.get(identity, 0) or 0)
            for identity in group_inodes
        )
        rows[key] = {
            "label": MIGRATION_OPTION_LABELS[key],
            "files": len(paths) + (
                int(extra_files.get(key, 0) or 0) if enabled else 0
            ),
            "bytes": group_bytes + (
                int(extra_bytes.get(key, 0) or 0) if enabled else 0
            ),
            "unreadable": int(unreadable.get(key, 0) or 0) if enabled else 0,
            "enabled": enabled,
        }

    # Count each physical path once, and each inode's bytes once, even where
    # two selected options overlap (for example a Docker bind under Documents).
    total_paths = {item[0] for item in total_entries}
    total_bytes = sum(int(inode_sizes.get(identity, 0) or 0) for identity in selected_inodes)
    for key in MIGRATION_OPTION_ORDER:
        if options.get(key, False):
            total_bytes += int(extra_bytes.get(key, 0) or 0)
            # Known metadata-only payload files are not represented in entries.
    docker = cache.get("docker_estimate", {}) if options.get("docker_images", False) else {}
    if docker:
        total_paths_count = len(total_paths) + int(docker.get("images_count", 0) or 0)
        total_bytes += int(docker.get("images_bytes", 0) or 0)
        rows["docker_images"]["files"] += int(docker.get("images_count", 0) or 0)
        rows["docker_images"]["bytes"] += int(docker.get("images_bytes", 0) or 0)
    else:
        total_paths_count = len(total_paths)
    total_files = total_paths_count + sum(
        int(extra_files.get(key, 0) or 0)
        for key in MIGRATION_OPTION_ORDER if options.get(key, False)
    )
    total_unreadable = sum(
        int(unreadable.get(key, 0) or 0)
        for key in MIGRATION_OPTION_ORDER if options.get(key, False)
    )
    # Per-root recursive details are required by the final archive plan, not
    # by the live checkbox table. Keep that work off the interactive path.
    roots = []
    by_root = []
    directories = 0
    if include_root_details:
        selected_root_strings = {
            raw
            for key in active_options
            for raw in cache.get("root_groups", {}).get(key, [])
        }
        # A root below an excluded folder of its parent must be archived on its own.
        separate = set(cache.get("separate_roots", []))
        for raw in sorted(selected_root_strings, key=lambda value: (value.count("/"), value)):
            if raw not in separate and any(
                    raw.startswith(parent.rstrip("/") + "/") for parent in roots):
                continue
            roots.append(raw)

        # Prefix matching avoids constructing pathlib objects for every pair
        # of roots and files. The archive path details are computed once here.
        for raw_root in roots:
            prefix = raw_root.rstrip("/") + "/"
            root_entries = [
                item for item in total_entries
                if item[0] == raw_root or item[0].startswith(prefix)
            ]
            root_inodes = {item[1] for item in root_entries}
            root_bytes = sum(int(inode_sizes.get(identity, 0) or 0) for identity in root_inodes)
            seen_directories = set()
            if cache.get("root_is_dir", {}).get(raw_root, False):
                seen_directories.add(raw_root)
            for item in root_entries:
                parent = item[0].rsplit("/", 1)[0]
                while parent == raw_root or parent.startswith(prefix):
                    seen_directories.add(parent)
                    if parent == raw_root:
                        break
                    parent = parent.rsplit("/", 1)[0]
            # Root detail must use exact failed paths. Category totals are
            # useful for the option summary but must never be repeated on each root.
            root_unreadable = sum(
                int(count or 0)
                for failed_path, count in unreadable_by_root.items()
                if failed_path == raw_root or failed_path.startswith(prefix)
            )
            root_directories = len(seen_directories)
            directories += root_directories
            by_root.append({
                "path": raw_root,
                "files": len(root_entries),
                "directories": root_directories,
                "bytes": root_bytes,
                "symlinks": 0,
                "unreadable": root_unreadable,
            })

    return {
        "rows": rows,
        "groups": rows,
        "by_root": by_root,
        "directories": directories,
        "files": total_files,
        "bytes": total_bytes,
        "human_size": human_bytes(total_bytes),
        "unreadable": total_unreadable,
        "required_free_bytes": int(total_bytes * 1.25 + 512 * 1024 * 1024),
        "required_free_human": human_bytes(int(total_bytes * 1.25 + 512 * 1024 * 1024)),
        "paths": roots,
        "raw_roots": sorted({
            raw for key in RAW_OPTIONS if key in active_options
            for raw in cache.get("root_groups", {}).get(key, [])
        }),
        "links": sorted(
            path for path, groups in cache.get("links", {}).items() if set(groups) & set(active_options)
        ),
        "linked_from": dict(cache.get("linked_from", {})),
        "docker_estimate": docker,
        "size_breakdown": {
            "categories": [
                {"key": key, "label": rows[key]["label"],
                 "files": rows[key]["files"], "bytes": rows[key]["bytes"],
                 "unreadable": rows[key]["unreadable"],
                 "size_human": human_bytes(rows[key]["bytes"])}
                for key in MIGRATION_OPTION_ORDER
            ],
            "total_files": total_files,
            "total_bytes": total_bytes,
            "total_unreadable": total_unreadable,
        },
    }


def _root_is_within(path,candidate):
    return path==candidate or candidate in path.parents


def classify_backup_root(raw_path,docker_estimate=None,home=HOME):
    """Classify one already-deduplicated archive root into one exclusive bucket."""
    docker_estimate=docker_estimate or {}
    try:
        root=Path(raw_path).resolve(strict=False)
    except (OSError,RuntimeError):
        root=Path(raw_path)
    try:
        home_path=Path(home).resolve(strict=False)
    except (OSError,RuntimeError):
        home_path=Path(home)

    if root==home_path or home_path in root.parents:
        return "home_files"

    # All VM dependencies selected below /var/lib/libvirt (images, NVRAM and swtpm)
    # share the virtual-machine category; no other libvirt state is selected wholesale.
    vm_roots=(Path("/var/lib/libvirt"),)
    if any(_root_is_within(root,candidate) for candidate in vm_roots):
        return "virtual_machines"

    waydroid_roots=(Path("/var/lib/waydroid"),Path("/etc/waydroid"))
    if any(_root_is_within(root,candidate) for candidate in waydroid_roots):
        return "waydroid"

    docker_roots=[]
    for item in docker_estimate.get("volume_details",[]):
        if item.get("mountpoint"):
            docker_roots.append(Path(item["mountpoint"]))
    for item in docker_estimate.get("bind_details",[]):
        if item.get("source"):
            docker_roots.append(Path(item["source"]))
    if any(_root_is_within(root,candidate) for candidate in docker_roots):
        return "docker_volumes"

    application_roots=(
        Path("/opt"),Path("/usr/local"),Path("/usr/share/applications"),
        Path("/var/lib/flatpak"),Path("/var/lib/snapd"),
    )
    if any(_root_is_within(root,candidate) for candidate in application_roots):
        return "applications"

    system_roots=(
        Path("/root"),Path("/etc"),Path("/var/cache/apt/archives"),
        Path("/var/lib/dpkg"),Path("/var/lib/apt"),Path("/var/lib/bluetooth"),
        Path("/var/lib/NetworkManager"),Path("/var/lib/AccountsService"),
    )
    if any(_root_is_within(root,candidate) for candidate in system_roots):
        return "system"

    return "other_files"


def source_size_breakdown(stats,docker_estimate,home=HOME):
    """Partition the archived filesystem into mutually exclusive, named categories."""
    labels={
        "home_files":"Home folder",
        "applications":"Applications and environments",
        "system":"System configuration and data",
        "virtual_machines":"Disks of virtual machines",
        "waydroid":"Waydroid data",
        "docker_volumes":"Docker volumes and bind mounts",
        "other_files":"Other archived data",
        "docker_images":"Exported Docker images",
    }
    counters={
        key:{"files":0,"bytes":0,"unreadable":0,"roots":[]}
        for key in ("home_files","applications","system","virtual_machines",
                    "waydroid","docker_volumes","other_files")
    }
    by_root_stats=stats.get("by_root",[])
    filesystem_files=int(stats.get("files",0) or 0)
    filesystem_bytes=int(stats.get("filesystem_bytes",stats.get("bytes",0)) or 0)
    home_path=Path(home).resolve(strict=False)
    # VM disks sized from stat() metadata (walk could not enumerate their
    # root-only directory). stats["bytes"]/["files"] already include them, so
    # they are only moved into the virtual_machines bucket here.
    vm_fallback_bytes=max(0,int(stats.get("vm_metadata_fallback_bytes",0) or 0))
    vm_fallback_files=max(0,int(stats.get("vm_metadata_fallback_files",0) or 0))
    vm_unknown_files=max(0,int(stats.get("vm_metadata_unknown_files",0) or 0))
    unobserved_bytes=max(0,int(stats.get("unobserved_bytes",0) or 0))

    if by_root_stats:
        for item in by_root_stats:
            key=classify_backup_root(item.get("path",""),docker_estimate,home)
            bucket=counters[key]
            bucket["files"]+=int(item.get("files",0) or 0)
            bucket["bytes"]+=int(item.get("bytes",0) or 0)
            bucket["unreadable"]+=int(item.get("unreadable",0) or 0)
            bucket["roots"].append(item.get("path",""))
    else:
        counters["other_files"]["files"]=max(0,filesystem_files-vm_fallback_files)
        counters["other_files"]["bytes"]=max(0,filesystem_bytes-vm_fallback_bytes)
        counters["other_files"]["unreadable"]=int(stats.get("unreadable",0) or 0)
    counters["virtual_machines"]["files"]+=vm_fallback_files
    counters["virtual_machines"]["bytes"]+=vm_fallback_bytes

    # Daemon-side fallback for root-owned named volumes which the unprivileged
    # scan could not enter. Add the bytes only if no measured parent already
    # accounts for the mountpoint; the file count remains a lower bound.
    volume_fallback_bytes=0
    by_root=[]
    for item in by_root_stats:
        try:
            by_root.append((Path(item.get("path","")).resolve(strict=False),item))
        except (OSError,RuntimeError):
            continue
    for detail in docker_estimate.get("volume_details",[]):
        raw_mount=detail.get("mountpoint")
        if not raw_mount:
            continue
        try:
            mount=Path(raw_mount).resolve(strict=False)
        except (OSError,RuntimeError):
            continue
        exact=next((item for root,item in by_root if root==mount),None)
        if exact is not None:
            if int(exact.get("bytes",0) or 0)==0 and int(exact.get("unreadable",0) or 0)>0:
                amount=int(detail.get("bytes",0) or 0)
                counters["docker_volumes"]["bytes"]+=amount
                volume_fallback_bytes+=amount
            continue
        if any(root==mount or root in mount.parents for root,_item in by_root):
            continue
        amount=int(detail.get("bytes",0) or 0)
        counters["docker_volumes"]["bytes"]+=amount
        volume_fallback_bytes+=amount

    docker_images_bytes=int(docker_estimate.get("images_bytes",0) or 0)
    docker_images_count=int(docker_estimate.get("images_count",0) or 0)
    filesystem_bytes+=volume_fallback_bytes
    total_files=filesystem_files+docker_images_count
    total_unreadable=sum(bucket["unreadable"] for bucket in counters.values())
    total_bytes=filesystem_bytes+docker_images_bytes

    # Display every active category in the same unit and precision. The display
    # rounding residual is assigned once so the visible category sum is exact.
    category_buckets=[]
    for key,bucket in counters.items():
        if bucket["files"] or bucket["bytes"] or bucket["unreadable"]:
            category_buckets.append({
                "key":key,"label":labels[key],"files":bucket["files"],
                "bytes":bucket["bytes"],"unreadable":bucket["unreadable"],
                "roots":bucket["roots"],
            })
    if docker_images_count or docker_images_bytes:
        category_buckets.append({
            "key":"docker_images","label":labels["docker_images"],
            "files":docker_images_count,"bytes":docker_images_bytes,
            "unreadable":0,"roots":[],
        })

    units=((1024**4,"TB"),(1024**3,"GB"),(1024**2,"MB"),(1024,"KB"),(1,"B"))
    scale,unit=next(((factor,label) for factor,label in units if total_bytes>=factor),units[-1])
    displays=[round(item["bytes"]/scale,1) for item in category_buckets]
    total_display=round(total_bytes/scale,1)
    if displays:
        residual=round(total_display-sum(displays),1)
        largest=max(range(len(displays)),key=lambda index:category_buckets[index]["bytes"])
        displays[largest]=round(displays[largest]+residual,1)
    for item,value in zip(category_buckets,displays):
        item["size_human"]=f"{value:.1f} {unit}"

    home_bucket=counters["home_files"]
    other_files=sum(bucket["files"] for key,bucket in counters.items() if key!="home_files")
    other_bytes=filesystem_bytes-int(home_bucket["bytes"])
    docker_images_display=next((x["size_human"] for x in category_buckets
                                if x["key"]=="docker_images"),f"{0.0:.1f} {unit}")

    # Keep the legacy three-field API for callers/tests; the overview uses
    # categories[] exclusively.
    legacy_values=[
        int(home_bucket["bytes"]),
        int(other_bytes),
        int(docker_images_bytes),
    ]
    legacy_displays=[round(value/scale,1) for value in legacy_values]
    legacy_total=round(total_bytes/scale,1)
    legacy_residual=round(legacy_total-sum(legacy_displays),1)
    legacy_largest=max(range(3),key=lambda index:legacy_values[index])
    legacy_displays[legacy_largest]=round(legacy_displays[legacy_largest]+legacy_residual,1)
    legacy_home,legacy_other,legacy_images=legacy_displays
    def legacy_text(value):
        return f"{value:.1f} {unit}"

    return {
        "home_files":int(home_bucket["files"]),
        "home_bytes":int(home_bucket["bytes"]),
        "home_unreadable":int(home_bucket["unreadable"]),
        "other_files":int(other_files),
        "other_bytes":int(other_bytes),
        "other_unreadable":sum(bucket["unreadable"] for key,bucket in counters.items()
                               if key!="home_files"),
        "docker_images_count":docker_images_count,
        "total_files":total_files,
        "total_unreadable":total_unreadable,
        "docker_images_bytes":docker_images_bytes,
        "filesystem_bytes":filesystem_bytes,
        "total_bytes":total_bytes,
        "home_human":legacy_text(legacy_home),
        "other_human":legacy_text(legacy_other),
        "docker_images_human":legacy_text(legacy_images),
        "docker_volume_fallback_bytes":volume_fallback_bytes,
        "vm_metadata_fallback_bytes":vm_fallback_bytes,
        "vm_metadata_fallback_files":vm_fallback_files,
        "vm_metadata_unknown_files":vm_unknown_files,
        "unobserved_bytes":unobserved_bytes,
        "total_human":legacy_text(legacy_total),
        "categories":category_buckets,
    }


def backup_plan(options=None,callback=None,roots=None,
                docker_meta=None,vm_meta=None,benchmark_compression_estimate=False):
    options=options or {}
    if docker_meta is None and options.get("docker_images",False) and shutil.which("docker"):
        docker_meta=docker_inventory()
    if vm_meta is None and options.get("vm_disks",False):
        vm_meta=vm_inventory()
    roots=(list(roots) if roots is not None
           else backup_roots(options,docker_meta=docker_meta,vm_meta=vm_meta))
    vm_paths=[
        str(item["path"])
        for group in ("disk_files","firmware_files","backing_files")
        for item in (vm_meta or {}).get(group,[])
        if isinstance(item,dict) and item.get("path")
    ]
    # Only disks that an archive root covers will be archived.
    vm_paths=_paths_within_roots(vm_paths,roots)
    candidates=[]
    candidate_groups=[]
    candidate_group_weights={}
    if benchmark_compression_estimate:
        stats=walk_inventory(roots,callback,"Estimating the package",0.0,0.78,candidates,
                             known_file_paths=vm_paths,sample_groups=candidate_groups,
                             sample_group_weights=candidate_group_weights)
    else:
        stats=walk_inventory(roots,callback,"Measuring the selected data",0.0,0.78,
                             known_file_paths=vm_paths)
    vm_fallback=known_file_metadata_fallback(vm_paths,stats.get("known_file_paths_scanned",[]))
    vm_metadata_sizes={
        str(item.get("path")):max(0,int(item.get("allocated_bytes",0) or 0))
        for item in (vm_meta or {}).get("disk_files",[])
        if isinstance(item,dict) and item.get("path")
    }
    metadata_fallback_files=0
    metadata_fallback_bytes=0
    for path in vm_fallback.get("unknown_paths",[]):
        amount=vm_metadata_sizes.get(str(path),0)
        if amount>0:
            metadata_fallback_files+=1
            metadata_fallback_bytes+=amount
    vm_fallback["bytes"]+=metadata_fallback_bytes
    vm_fallback["files"]+=metadata_fallback_files
    vm_fallback["unknown_files"]=max(
        0,int(vm_fallback.get("unknown_files",0))-metadata_fallback_files
    )
    stats["bytes"]=int(stats["bytes"])+vm_fallback["bytes"]
    stats["files"]=int(stats["files"])+vm_fallback["files"]
    stats["vm_metadata_fallback_bytes"]=vm_fallback["bytes"]
    stats["vm_metadata_fallback_files"]=vm_fallback["files"]
    stats["vm_metadata_unknown_files"]=vm_fallback["unknown_files"]
    stats["vm_metadata_fallback_paths"]=vm_fallback["paths"]
    stats["vm_metadata_unknown_paths"]=vm_fallback["unknown_paths"]
    # Bytes never seen by the compression sample: estimated without compression.
    # Root-only VM disks first; unreadable Docker volumes are added below.
    stats["unobserved_bytes"]=vm_fallback["bytes"]
    sample_report={}
    if benchmark_compression_estimate:
        sample=read_compression_sample(candidates,candidate_groups=candidate_groups,
                                       group_weights=candidate_group_weights,report=sample_report)
        if callback:
            progress(callback,f"Compression sample: {human_bytes(len(sample))} of real data…",0.82)
        benchmark=benchmark_compression(sample,callback)
    else:
        sample=b""
        benchmark={}
    docker_estimate=docker_payload_estimate(options,docker_meta=docker_meta)
    if benchmark_compression_estimate:
        docker_estimate["compression_sample"]={
            "method":("Sample stratified by source root and weighted by volume: up to "
                      f"{COMPRESSION_SAMPLE_MAX_CANDIDATES} files of at least "
                      f"{human_bytes(COMPRESSION_SAMPLE_MIN_FILE_BYTES)}, equal share for each readable root "
                      "(the 1 or 2 biggest files and a deterministic uniform draw); up to "
                      f"{human_bytes(COMPRESSION_SAMPLE_PER_FILE)} for each file at first, then an additional "
                      "budget shared between the roots in proportion to the counted bytes (hard links "
                      "counted once), limited to their capacity and redistributed (water-filling), in "
                      "deterministic windows without overlap; "
                      f"{human_bytes(COMPRESSION_SAMPLE_LIMIT)} at most. The root-only VM disks and "
                      "the unreadable Docker volumes have no sample: counted without "
                      "compression (ratio 1.0)."),
            "strategy":"root_stratified_volume_weighted",
            "files":len(candidates),
            "groups":int(sample_report.get("groups_count",0)),
            "bytes":len(sample),
            "planned_bytes":int(sample_report.get("planned_bytes",0)),
            "limit_bytes":int(sample_report.get("limit_bytes",COMPRESSION_SAMPLE_LIMIT)),
            "per_file_bytes":int(sample_report.get("per_file_bytes",COMPRESSION_SAMPLE_PER_FILE)),
            "max_candidates":COMPRESSION_SAMPLE_MAX_CANDIDATES,
            "min_file_bytes":COMPRESSION_SAMPLE_MIN_FILE_BYTES,
            "unreadable_files":int(sample_report.get("unreadable_files",0)),
            "strata":[{"root":str(item["group"]),"weight_bytes":int(item["weight_bytes"]),
                       "candidates":int(item["candidates"]),"sample_bytes":int(item["sample_bytes"])}
                      for item in sample_report.get("groups",[])],
        }
    size_breakdown=source_size_breakdown(dict(stats),docker_estimate)
    # Root-owned Docker volumes omitted by the scan are sized by the daemon only:
    # never sampled, so they join the uncompressed (ratio 1.0) floor as well.
    docker_unobserved=max(0,int(size_breakdown.get("docker_volume_fallback_bytes",0) or 0))
    unobserved_bytes=int(vm_fallback["bytes"])+docker_unobserved
    stats["unobserved_bytes"]=unobserved_bytes
    stats["unobserved_vm_bytes"]=int(vm_fallback["bytes"])
    stats["unobserved_docker_volume_bytes"]=docker_unobserved
    size_breakdown["unobserved_bytes"]=unobserved_bytes
    if benchmark_compression_estimate:
        docker_estimate["compression_sample"]["unobserved_bytes"]=unobserved_bytes
        docker_for_estimation=dict(docker_estimate)
        # Named-volume Mountpoints and bind paths are already included in the walk.
        docker_for_estimation["volumes_bytes"]=0
        stats_for_estimation={**stats,"bytes":size_breakdown["filesystem_bytes"]}
        estimates=estimate_compression(stats_for_estimation,benchmark,docker_for_estimation)
    else:
        estimates={}
    required_free_bytes=int(size_breakdown["total_bytes"]*1.25+512*1024*1024)
    plan={"paths":[str(p) for p in roots],**stats,
            "filesystem_bytes":size_breakdown["filesystem_bytes"],"size_breakdown":size_breakdown,
            "bytes":size_breakdown["total_bytes"],"human_size":size_breakdown["total_human"],
            "compression_benchmark":(
                {"sample_bytes":len(sample),"sample_human":human_bytes(len(sample)),
                 "profiles":benchmark} if benchmark_compression_estimate else None
            ),
            "docker_estimate":docker_estimate,
            "compression_estimates":estimates,
            "required_free_bytes":required_free_bytes,
            "required_free_human":human_bytes(required_free_bytes),
            "encrypted":False,"note":"Unencrypted copy: all the files taken are plain.",
            "warnings":[
                "Only the folders that can be made again, and whose nature is proved, are left out; "
                "each one is named, with its size and the reason, in NOT-INCLUDED.md.",
                "The estimation scan has no privileges: the protected paths are counted as unreadable and may be underestimated; the archive made through PolicyKit may nevertheless include them.",
                "The Docker sizes are estimated by the daemon; the real contents of the volumes may differ."]}
    if vm_fallback["files"]:
        plan["warnings"].append(
            f"{vm_fallback['files']} VM disks in a folder that cannot be listed: size "
            f"estimated from stat() metadata ({human_bytes(vm_fallback['bytes'])}, physical "
            "st_blocks allocation for the sparse images), without reading the content; no compression "
            "assumed for this volume.")
    if vm_fallback["unknown_files"]:
        plan["warnings"].append(
            f"{vm_fallback['unknown_files']} VM disks without accessible metadata: "
            "unknown size, not counted in the estimate.")
    if docker_unobserved:
        plan["warnings"].append(
            f"Docker volumes unreadable without privileges: {human_bytes(docker_unobserved)} estimated "
            "by the daemon, without a sample; no compression assumed (ratio 1.0) for this volume.")
    return plan

def remote_only_restore_script():
    """New-package internal marker: validate extraction, never apply data."""
    return """#!/usr/bin/env bash
set -Eeuo pipefail
ROOT="$(realpath -e -- "$(dirname -- "$0")/..")"
[[ -d "$ROOT/migration" && ! -L "$ROOT/migration" ]] || {
  echo "Migration folder missing or invalid." >&2; exit 2;
}
[[ -f "$ROOT/migration/manifest.json" && ! -L "$ROOT/migration/manifest.json" ]] || {
  echo "Migration manifest missing or invalid." >&2; exit 2;
}
echo "Extraction checked. No data was applied to the system."
echo "The reconstruction must be driven by the assistant (ChatGPT with Desktop Commander)."
echo "No copy, installation, privileged command or local change was made."
"""



def archive_member_path_for(source_path, roots):
    """Map an absolute source path to the archive member path of its covering root."""
    source_path=Path(source_path)
    try:
        source_resolved=source_path.resolve(strict=False)
    except (OSError,RuntimeError):
        source_resolved=source_path
    matches=[]
    for raw in roots:
        root=Path(raw)
        try:
            root_resolved=root.resolve(strict=False)
        except (OSError,RuntimeError):
            root_resolved=root
        if source_resolved==root_resolved:
            relative=Path()
        elif root_resolved in source_resolved.parents:
            relative=source_resolved.relative_to(root_resolved)
        else:
            continue
        archive_base=Path(str(root).lstrip("/"))
        candidate=(archive_base/relative).as_posix()
        matches.append((len(root_resolved.parts),candidate))
    if not matches:
        return str(source_path).lstrip("/")
    return max(matches,key=lambda item:item[0])[1]


def write_text(path,text):
    """Write a report; a file name that is not valid UTF-8 is shown escaped."""
    Path(path).write_text(text,encoding="utf-8",errors="backslashreplace")


def write_json(path,value):
    write_text(path,json.dumps(value,ensure_ascii=False,indent=2))


def copy_flatpak_remote_keys(folder,rows,key_folders=None):
    """Each Flatpak remote's public key: re-adding a remote with its address alone fails its signature check."""
    key_folders=key_folders or {"system":Path("/var/lib/flatpak/repo"),"user":HOME/".local/share/flatpak/repo"}
    copied=[]
    for row in rows:
        fields=row.split("\t")
        name=fields[0].strip() if fields else ""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*",name):
            continue
        installations=[item for item in ("user","system") if item in fields[1:]] or ["system","user"]
        for installation in installations:
            key=key_folders[installation]/f"{name}.trustedkeys.gpg"
            try:
                if key.is_file() and not key.is_symlink() and 0<key.stat().st_size<=1024*1024:
                    folder.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(key,folder/f"{name}.trustedkeys.gpg")
                    copied.append(name)
                    break
            except OSError:
                continue
    return copied


def write_package_lists(folder,packages):
    """One readable list per package manager, in the order used to reinstall."""
    def write(name,items):
        write_text(folder/name,"".join(f"{item}\n" for item in items))
    apt=packages.get("apt_profile") or {}
    write("apt-manual.txt",packages.get("apt_manual",[]))
    if apt.get("available"):
        # Packages without repository would make the whole `apt install` fail.
        write("apt-added.txt",[item["name"] for item in apt["added"] if not item["local_deb"]])
        write("apt-local-deb.txt",[f"{item['name']} {item['version']}" for item in apt["local_debs"]])
        write("apt-added-dependencies.txt",apt["dependencies"])
        write("apt-kernels.txt",apt["kernels"])
    write("apt-holds.txt",apt.get("holds",[]))
    write("foreign-architectures.txt",apt.get("foreign_architectures",[]))
    write_json(folder/"apt-profile.json",apt_profile.mask_value(apt))
    write("flatpak.txt",[row.split("\t")[0] for row in packages.get("flatpak",[])])
    write("flatpak-remotes.txt",[apt_profile.mask_credentials(row) for row in packages.get("flatpak_remotes",[])])
    copy_flatpak_remote_keys(folder/"flatpak-remote-keys",packages.get("flatpak_remotes",[]))
    write("vscode.txt",[row.split("@")[0] for row in packages.get("vscode",[])])
    models=restore_catalog.ollama_model_records(packages)
    write("ollama.txt",[model["name"] for model in models])
    recipes=packages.get("ollama_modelfiles") or {}
    used=set()
    for model in models:
        if model["name"] in recipes:
            safe=re.sub(r"[^A-Za-z0-9._-]+","_",model["name"]).strip("._") or "model"
            while safe in used: safe+="_"
            used.add(safe)
            model["modelfile"]=f"ollama-modelfiles/{safe}.Modelfile"
            (folder/"ollama-modelfiles").mkdir(exist_ok=True)
            write_text(folder/model["modelfile"],recipes[model["name"]])
    if models:
        write_json(folder/"ollama-models.json",{"source":packages.get("ollama_source",""),"models":models})
    write("snap.txt",packages.get("snap",[]))
    write("pipx.txt",packages.get("pipx",{}))
    for name,key in (("pip-global.txt","pip_global"),("npm-global.txt","npm_global"),
                     ("cargo-install.txt","cargo")):
        write(name,[apt_profile.mask_credentials(row) for row in packages.get(key,[])])


def added_software_markdown(profile):
    """“Software you added”, grouped by origin: the list to reinstall."""
    if not profile.get("available"):
        return []
    text=["## Software you added (APT)","",
          f"Base of the distribution set aside according to: {profile.get('base_source','')}. "
          f"{len(profile.get('dependencies',[]))} other packages come back with these ones "
          f"(apt-added-dependencies.txt) and {len(profile.get('kernels',[]))} kernel packages are apart "
          "(apt-kernels.txt), not to be installed again.",""]
    groups={}
    for item in profile.get("added",[]):
        groups.setdefault(item["origin"] or ("" if item["local_deb"] else "unknown origin"),[]).append(item)
    for origin in sorted((key for key in groups if key),key=lambda key:(len(groups[key]),key)):
        text+=[f"- Repository {origin}: "+", ".join(item["name"] for item in groups[origin])]
    if profile.get("local_debs"):
        text+=["","**Installed from a .deb file, without a repository: to be downloaded from the publisher**",""]
        text+=[f"- {item['name']} {item['version']}" for item in profile["local_debs"]]
    loose=profile.get("unreferenced_keys") or {}
    if loose.get("keys"):
        text+=["","**To be checked: repository keys that no source uses**","",
               "These keys are in /etc/apt/keyrings, but no source line names them with signed-by: "
               "APT does not use them. If “apt update” reports NO_PUBKEY for one of the sources below, "
               "add “signed-by=/etc/apt/keyrings/NAME-OF-THE-KEY” to its line (on the old computer, "
               "this repository probably already fails).",""]
        text+=[f"- Key: {name}" for name in loose["keys"]]
        text+=[f"- Source without signed-by: {name}" for name in loose.get("sources",[])]
    other=[item for item in profile.get("added",[]) if not item["same_version_available"] and not item["local_deb"]]
    newer=[item for item in other if apt_profile.newer_than_repository(item)]
    if newer and profile.get("origins_known"):
        # The repository would install an older version on the new computer.
        text+=["","**More recent than the repository: the repository would install an older version**",""]
        text+=[f"- {item['name']}: {apt_profile.newer_than_repository(item)}" for item in newer]
    other=[item for item in other if item not in newer]
    if other and profile.get("origins_known"):
        text+=["","Installed version different from the one of the repository (update waiting):",""]
        text+=[f"- {item['name']} {item['version']}" for item in other]
    return text+[""]


def write_metadata(stage,report):
    m=stage/"migration"
    (m/"packages").mkdir(parents=True)
    (m/"reports").mkdir()
    (m/"software").mkdir()
    # URLs of repositories can carry “user:password@”: hidden in every report.
    safe_report=apt_profile.mask_value(json.loads(json.dumps(report)))
    docker=safe_report.get("docker",{})
    if isinstance(docker,dict):
        # Raw inspect payloads can contain environment values and credentials.
        docker.pop("container_inspect",None)
        docker.pop("volume_inspect",None)
        docker.pop("network_inspect",None)
    profile=safe_report.get("system_profile")
    if isinstance(profile,dict):
        profile.pop("_dconf_exports",None)
        profile.pop("_dconf_complete",None)
    write_json(m/"manifest.json",safe_report)
    # This internal compatibility marker is deliberately non-operative.
    (m/"restore.sh").write_text(remote_only_restore_script(),encoding="utf-8")
    (m/"restore.sh").chmod(0o755)
    write_package_lists(m/"packages",report["packages"])
    write_json(m/"reports/summary.json",report["summary"])
    write_json(m/"reports/coverage.json",report["coverage"])

    # Portable system profile and text Dconf exports. Do not copy a binary
    # dconf database or entire /etc tree.
    source_profile=report.get("system_profile")
    if isinstance(source_profile,dict):
        system_profile.write_system_profile(m,dict(source_profile))
    system=report.get("system") if isinstance(report.get("system"),dict) else {}
    state=m/"system-config"
    state.mkdir()
    for name,key in (("groups.txt","groups"),("enabled-units.txt","services_enabled"),
                     ("masked-units.txt","services_masked"),("enabled-user-units.txt","user_services"),
                     ("timers.txt","systemd_timers"),("crontab.txt","user_crontab")):
        write_text(state/name,"".join(f"{item}\n" for item in system.get(key,[])))
    references=[]
    for item in report.get("system_reference_files",[]):
        if isinstance(item,dict):
            references.append({
                "path":str(item.get("path","")),
                "bytes":int(item.get("bytes",0) or 0),
                "readable":bool(item.get("readable",False)),
            })
    write_json(m/"system-reference-paths.json",references)
    missing=report.get("not_included",[])
    write_json(m/"NOT-INCLUDED.json",missing)
    write_text(m/"NOT-INCLUDED.md",not_included_markdown(missing,failures=report.get("inventory_failures") or ()))

    software=report.get("software_catalog",{})
    write_json(m/"software/SOFTWARE-CATALOG.json",apt_profile.mask_value(software))
    lines=["# Software catalogue — sources and new installation","",
           "This catalogue lists the programs and where they come from. It contains no downloaded installer.",
           ""]
    lines+=added_software_markdown(report["packages"].get("apt_profile") or {})
    scout=software.get("mint_update_scout",{})
    lines.append(f"- Update Scout: {scout.get('matched_items',0)} programs corroborated by {scout.get('records_count',0)} SQLite observations, read-only.")
    lines+=software_discovery.scout_elsewhere_lines(scout)
    if scout.get("unknown_to_catalog"):
        lines.append("- Followed by Update Scout, but missing from this catalogue under this name (to be checked): "
                     +", ".join(scout["unknown_to_catalog"])+".")
    lines.append(f"- Global Python references: {len(software.get('python_global_reference',[]))}; no grouped installation is allowed.")
    lines.append("")
    added={row["name"] for row in (report["packages"].get("apt_profile") or {}).get("added",[])}
    for item in software.get("items",[]):
        if added and item.get("installer_kind")=="apt" and item.get("source")=="APT":
            continue  # already listed above, by origin
        lines.append("## "+str(item.get("name","Application")))
        lines.append("- Type: "+str(item.get("installer_kind","unknown")))
        lines.append("- Source: "+str(item.get("source","unknown")))
        lines.append("- Local version: "+str(item.get("current_version","not identified")))
        if item.get("repository"):
            lines.append("- Repository: https://github.com/"+str(item["repository"]))
        if item.get("official_website"):
            lines.append("- Publisher: "+str(item["official_website"]))
        if item.get("latest_release_url"):
            lines.append("- Release: "+str(item["latest_release_url"]))
        scout_item=item.get("update_scout",{})
        if scout_item:
            lines.append("- Update Scout: installed version "+str(scout_item.get("installed_version") or "not observed")
                         +"; available version "+str(scout_item.get("available_version") or "not observed")
                         +"; observation "+("recent" if scout_item.get("fresh") else "old / to be confirmed"))
        lines.append("- Action: "+str(item.get("reinstall_recommendation","to be reviewed")))
        lines.append("")
    write_text(m/"software/SOFTWARE-CATALOG.md",apt_profile.mask_credentials("\n".join(lines)))

    plan=report.get("backup_plan",{})
    data_roots=[]
    for item in plan.get("archive_roots",[]):
        data_roots.append({
            "source_path":str(item.get("source_path","")),
            "archive_path":str(item.get("archive_path","")),
            "category":str(item.get("category","")),
            "files":int(item.get("files",0) or 0),
            "bytes":int(item.get("bytes",0) or 0),
            "unreadable":int(item.get("unreadable",0) or 0),
            "measurement_complete":int(item.get("unreadable",0) or 0)==0,
            **({"linked_from":str(item["linked_from"])} if item.get("linked_from") else {}),
        })
    write_json(m/"data-roots.json",data_roots)

    vm=report.get("virtual_machines",{})
    migration_options=report.get("migration_options",{})
    if vm.get("available") and migration_options.get("vm_disks",False):
        vm_root=m/"virtual-machines"
        (vm_root/"domains").mkdir(parents=True,exist_ok=True)
        (vm_root/"pools").mkdir(parents=True,exist_ok=True)
        for item in vm.get("domain_xml",[]):
            safe=re.sub(r"[^A-Za-z0-9_.-]+","_",item.get("name","guest"))
            digest=hashlib.sha256(item.get("name","guest").encode("utf-8")).hexdigest()[:8]
            (vm_root/"domains"/f"{safe}_{digest}.xml").write_text(item.get("xml",""),encoding="utf-8")
        for item in vm.get("pool_xml",[]):
            safe=re.sub(r"[^A-Za-z0-9_.-]+","_",item.get("name","pool"))
            digest=hashlib.sha256(item.get("name","pool").encode("utf-8")).hexdigest()[:8]
            (vm_root/"pools"/f"{safe}_{digest}.xml").write_text(item.get("xml",""),encoding="utf-8")
        (vm_root/"disk-files.json").write_text(
            json.dumps(vm.get("disk_files",[]),ensure_ascii=False,indent=2),encoding="utf-8")
        (vm_root/"firmware-files.json").write_text(
            json.dumps(vm.get("firmware_files",[]),ensure_ascii=False,indent=2),encoding="utf-8")
        (vm_root/"tpm-state-dirs.json").write_text(
            json.dumps(vm.get("tpm_state_dirs",[]),ensure_ascii=False,indent=2),encoding="utf-8")
        (vm_root/"backing-files.json").write_text(
            json.dumps(vm.get("backing_files",[]),ensure_ascii=False,indent=2),encoding="utf-8")
        (vm_root/"backing-chain-checks.json").write_text(
            json.dumps(vm.get("backing_chain_checks",[]),ensure_ascii=False,indent=2),encoding="utf-8")
        (vm_root/"inventory.json").write_text(
            json.dumps({k:vm.get(k,[]) for k in (
                "connection","guests","pools","storage","disk_files","firmware_files",
                "tpm_state_dirs","backing_files","backing_chain_checks","uncopied_disks","warnings")},
                ensure_ascii=False,indent=2),encoding="utf-8")
    (m/"README.txt").write_text(restore_assistant.migration_guide(),encoding="utf-8")
    catalog=restore_catalog.build_restore_catalog(report)
    catalog=apt_profile.mask_value(catalog)
    write_json(m/"RESTORE-CATALOG.json",catalog)
    write_text(m/"RESTORE-CATALOG.md",restore_catalog.catalog_markdown(catalog))


def docker_container_inspect_for_restore(containers):
    """Keep complete Docker configuration for the user-requested reproducible migration."""
    return [copy.deepcopy(item) for item in containers if isinstance(item,dict)]


def docker_volume_inspect_for_restore(volumes):
    """Keep the complete volume definition, including labels and driver options."""
    return [copy.deepcopy(item) for item in volumes if isinstance(item,dict)]


def docker_network_inspect_for_restore(networks):
    """Keep network driver, IPAM, labels and options for reconstruction."""
    return [copy.deepcopy(item) for item in networks if isinstance(item,dict)]


def refresh_running_containers(docker):
    """Replace the state seen by the scan by the present one, before stopping anything.

    A container started since the scan joins the list, so that it is stopped as well. When Docker
    does not answer, nobody knows what is running: copying its data would be a guess, so it is refused.
    """
    if not docker.get("available"):
        return
    running=running_containers()
    known=set()
    for container in docker.get("container_inspect",[]):
        name=container.get("Name","").lstrip("/")
        known.add(name)
        if isinstance(container.get("State"),dict):
            container["State"]["Running"]=name in running
    for name in sorted(running-known):
        rc,out,err=command(["docker","inspect",name],35)
        try:
            found=[item for item in json.loads(out) if isinstance(item,dict)] if rc==0 else []
        except (ValueError,TypeError):
            found=[]
        if not found:
            raise RuntimeError(f"The Docker container {name} is running, but Docker does not say which data it "
                               f"uses. Nothing was copied. {str(err or '').strip()[-300:]}")
        for container in found:
            for mount in container.get("Mounts") or []:
                if mount.get("Type")=="volume" and mount.get("Name") not in docker.get("volumes",[]):
                    raise RuntimeError(f"The Docker container {name} uses a volume created since the analysis "
                                       f"({mount.get('Name')}). Update the analysis, then start the creation again.")
        docker.setdefault("container_inspect",[]).extend(found)
    refuse_containers_lost_when_stopped(docker)


def _holds_copied_data(mount):
    """True for a volume or a bind whose files are copied, and for which its container is stopped."""
    if mount.get("Type")=="volume":
        return bool(mount.get("Name"))
    source=str(mount.get("Source") or "")
    if mount.get("Type")!="bind" or not source.startswith("/") or _inside(source,("/proc","/sys","/dev")):
        return False
    try:
        mode=os.stat(source).st_mode
    except OSError:
        return True
    return stat.S_ISDIR(mode) or stat.S_ISREG(mode) or stat.S_ISFIFO(mode)


def refuse_containers_lost_when_stopped(docker):
    """Docker deletes a container started with --rm as soon as it stops: never stop one for a copy."""
    lost=sorted(
        container.get("Name","").lstrip("/") for container in docker.get("container_inspect",[])
        if (container.get("HostConfig") or {}).get("AutoRemove") and (container.get("State") or {}).get("Running")
        and any(_holds_copied_data(mount) for mount in container.get("Mounts") or []))
    if lost:
        raise RuntimeError(
            f"Docker container started with “--rm”: {', '.join(lost)}. Docker would delete it, with its unnamed "
            "volumes, as soon as it is stopped for the copy. Nothing was copied or stopped. If it can be lost, stop it "
            "yourself (“docker stop”), update the analysis, then start again; otherwise, untick “Docker”.")


def still_down(names):
    """Containers started again after the copy, and no longer running at the end: [{"name","error"}]."""
    if not names:
        return []
    try:
        running=running_containers()
    except RuntimeError:
        return [{"name":name,"error":"Docker no longer answers: unknown state"} for name in sorted(names)]
    return [{"name":name,"error":"started again, then stopped again"} for name in sorted(set(names)-running)]


def containers_down_text(containers):
    """What to do about the containers of this computer that did not come back; "" without any."""
    if not containers:
        return ""
    names=[item["name"] for item in containers]
    title=("A Docker container of this computer has not been running since it was stopped for the copy:" if len(names)==1
           else f"{len(names)} Docker containers of this computer have not been running since they were stopped for the copy:")
    return "\n".join([title,*(f"• {item['name']}: {item['error']}" for item in containers),
                      "To start again: docker start "+" ".join(names)])


def running_containers():
    """Names of the containers running now; an error when Docker does not say."""
    rc,out,err=command(["docker","ps","--format","{{.Names}}"],60)
    if rc!=0:
        raise RuntimeError(
            "Docker is installed, but it does not answer: it is impossible to know which containers are running and to "
            "copy their data without risk. Start Docker (or check that this account has access to it), or untick "
            f"“Docker”. Nothing was copied. {str(err or '').strip()[-300:]}")
    return {row.split("\t",1)[0].strip() for row in out.splitlines()}-{""}


def restarted_during_copy(stopped):
    """Containers stopped for the copy and found running after it: [{"what","path","kind","error"}]."""
    if not stopped:
        return []
    try:
        running=running_containers()
    except RuntimeError:
        return [{"what":"Docker data","path":"Docker","kind":"docker",
                 "error":"Docker no longer answers: it is impossible to check that the containers stayed stopped "
                         "during the copy"}]
    return [{"what":f"data of the Docker container {name}","path":name,"kind":"docker",
             "error":"the container was started again during the copy: its data may have changed on the way"}
            for name in sorted(set(stopped)&running)]


def export_docker(stage,report,callback=None,options=None,defer_restart=False,planned_roots=None,
                  control=None,before_stop=None):
    """Save the images, then stop the containers whose data is about to be read.

    before_stop(name) is called just before each stop, so that the container
    can be started again even if this program disappears.
    """
    options=options or {}
    before_stop=before_stop or (lambda _name: None)
    if not options.get("docker_images", False):
        return {"images_saved":0,"volumes_exported":0,"volumes_inventoried":0,
                "warnings":[],"skipped":True}
    droot=stage/"migration"/"docker"; droot.mkdir(parents=True,exist_ok=True)
    docker=report["docker"]
    if not docker["available"]:
        return {"images_saved":0,"volumes_exported":0,"warnings":["Docker not available"]}
    warnings=[]; saved=[]; exported=[]
    image_groups={}
    for row in docker["images"]:
        fields=str(row).split("\t")
        name=fields[0].strip() if fields else ""
        image_id=fields[2].strip() if len(fields)>2 else ""
        # Legacy/test inventory rows without IDs remain individually addressable.
        identity=image_id or name
        if not identity:
            continue
        group=image_groups.setdefault(identity,{"names":[]})
        if name and name!="<none>:<none>" and name not in group["names"]:
            group["names"].append(name)

    if options.get("docker_images",False):
        groups=list(image_groups.items())
        for i,(identity,group) in enumerate(groups):
            # Save all tags for one immutable image ID in a single tar file.
            # This preserves the references without exporting the same layers
            # repeatedly when several tags point to the same image.
            references=group["names"] or [identity]
            base_name=group["names"][0] if group["names"] else identity
            safe_name=re.sub(r"[^A-Za-z0-9_.-]+","_",base_name)[:140].strip("._") or "image"
            short_hash=hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
            fname=f"{safe_name}_{short_hash}.tar"
            target=droot/fname
            progress(callback,f"Docker export: image {base_name}",0.42+0.06*(i+1)/max(1,len(groups)))
            save=["docker","save","-o",str(target),*references]
            rc,_,err=control.run(save) if control else command(save,None)
            if rc==0 and target.exists():
                saved.append(str((Path("migration")/"docker"/fname)))
            else:
                target.unlink(missing_ok=True)
                raise RuntimeError(
                    f"The Docker image {base_name} cannot be exported. "
                    f"The backup is cancelled, to avoid an incomplete package: {err}"
                )
    (droot/"images.txt").write_text("\n".join(saved)+"\n",encoding="utf-8")
    # Preserve full inspection for the user-requested reproducible migration.
    # The archive is intentionally unencrypted; never echo values into chat/logs.
    containers_for_restore=docker_container_inspect_for_restore(docker.get("container_inspect",[]))
    volumes_for_restore=docker_volume_inspect_for_restore(docker.get("volume_inspect",[]))
    networks_for_restore=docker_network_inspect_for_restore(docker.get("network_inspect",[]))
    (droot/"container-inspect.json").write_text(
        json.dumps(containers_for_restore,ensure_ascii=False,indent=2),encoding="utf-8")
    (droot/"volume-inspect.json").write_text(
        json.dumps(volumes_for_restore,ensure_ascii=False,indent=2),encoding="utf-8")
    (droot/"network-inspect.json").write_text(
        json.dumps(networks_for_restore,ensure_ascii=False,indent=2),encoding="utf-8")
    bind_mounts=[]
    bind_seen=set()
    bind_containers=set()
    for container in docker.get("container_inspect",[]):
        cname=container.get("Name","").lstrip("/")
        for mount in container.get("Mounts",[]):
            source=mount.get("Source")
            if mount.get("Type")=="bind" and source and Path(source).is_absolute():
                source_path=Path(source)
                if any(source_path==Path(root) or Path(root) in source_path.parents
                       for root in ("/proc","/sys","/dev")):
                    warnings.append(
                        f"Docker bind mount that is not persistent, ignored ({source}): pseudo file system /proc, /sys or /dev."
                    )
                    continue
                try:
                    source_mode=source_path.stat().st_mode
                except FileNotFoundError as exc:
                    raise RuntimeError(
                        f"Docker bind source not found: {source}. "
                        "The consistent backup is cancelled before the containers are stopped."
                    ) from exc
                except PermissionError:
                    source_mode=None
                except OSError as exc:
                    raise RuntimeError(
                        f"Docker bind source not accessible: {source}: {exc}"
                    ) from exc
                if source_mode is not None and (
                    stat.S_ISSOCK(source_mode) or stat.S_ISCHR(source_mode) or stat.S_ISBLK(source_mode)
                ):
                    warnings.append(
                        f"Docker bind mount not archived ({source}): socket or device that is not persistent."
                    )
                    continue
                if source_mode is not None and not (
                    stat.S_ISDIR(source_mode) or stat.S_ISREG(source_mode) or stat.S_ISFIFO(source_mode)
                ):
                    warnings.append(f"Docker bind mount not supported ({source}); ignored.")
                    continue
                if container.get("State",{}).get("Running"):
                    bind_containers.add(cname)
                if source in bind_seen:
                    continue
                bind_seen.add(source)
                _,mountpoint,_=command(["findmnt","-T",source,"-n","-o","TARGET"],10)
                bind_mounts.append({
                    "source":source,"mountpoint":mountpoint.strip() if mountpoint.strip() else "/",
                    "destination":mount.get("Destination",""),
                    "container":cname,
                    "read_write":bool(mount.get("RW",False)),
                })
    (droot/"bind-mounts.json").write_text(
        json.dumps(bind_mounts,ensure_ascii=False,indent=2),encoding="utf-8")
    volume_infos={item.get("Name"):item for item in docker.get("volume_inspect",[])
                  if item.get("Name")}
    volume_root=Path("/var/lib/docker/volumes")
    volume_map=[]
    exported=[]
    planned_resolved=None
    if planned_roots is not None:
        planned_resolved=[]
        for raw in planned_roots:
            try: planned_resolved.append(Path(raw).resolve())
            except OSError: planned_resolved.append(Path(raw))

    # Every bind source reported by Docker must be present in the archive plan.
    # A stale scan or a permission-filtered root would otherwise yield a manifest
    # that promises a bind restore for data that was never archived.
    if planned_roots is not None:
        bind_plan=[]
        for raw in planned_roots:
            try: bind_plan.append(Path(raw).resolve(strict=False))
            except OSError: bind_plan.append(Path(raw))
        for item in bind_mounts:
            source=Path(item["source"])
            try: resolved=source.resolve(strict=False)
            except OSError: resolved=source
            if not any(resolved==root or root in resolved.parents for root in bind_plan):
                raise RuntimeError(
                    f"The Docker bind mount {source} is missing from the backup plan. "
                    "Run the analysis again before creating the package."
                )

    # Every named volume must have a real host mountpoint included in the plan.
    # The archive helper will read the mountpoint directly, preserving sparse
    # extents, hardlinks, ACLs and xattrs with the same path as other source files.
    for volume in docker.get("volumes",[]):
        info=volume_infos.get(volume,{})
        mountpoint=Path(info.get("Mountpoint") or (volume_root/volume/"_data"))
        if not str(mountpoint).startswith("/"):
            raise RuntimeError(
                f"The Docker mount point of {volume} is not absolute: {mountpoint}. "
                "The backup is cancelled."
            )
        # A stale Docker volume inspection must not lead to stopping its
        # containers and then silently packaging an absent data directory.
        # PermissionError is different: the interactive user may not traverse
        # /var/lib/docker, but the privileged archive helper can still read it.
        try:
            mount_stat=mountpoint.stat()
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Mount point of the Docker volume {volume} not found: {mountpoint}. "
                "The consistent backup is cancelled before the containers are stopped."
            ) from exc
        except PermissionError:
            mount_stat=None
        except OSError as exc:
            raise RuntimeError(
                f"Mount point of the Docker volume {volume} not accessible: {mountpoint}: {exc}"
            ) from exc
        if mount_stat is not None and not stat.S_ISDIR(mount_stat.st_mode):
            raise RuntimeError(
                f"The mount point of the Docker volume {volume} is not a folder: {mountpoint}. "
                "The backup is cancelled."
            )
        try:
            resolved=mountpoint.resolve(strict=False)
        except OSError:
            resolved=mountpoint
        if planned_resolved is not None and not any(
            resolved==root or root in resolved.parents for root in planned_resolved
        ):
            raise RuntimeError(
                f"The Docker volume {volume} ({mountpoint}) is missing from the backup plan. "
                "Run the analysis again before creating the package."
            )
        rel=str(mountpoint).lstrip("/")
        volume_map.append(f"{volume}|{rel}")
        exported.append({"name":volume,"path":rel,"method":"filesystem-root"})

    volume_mounts={}
    for container in docker.get("container_inspect",[]):
        cname=container.get("Name","").lstrip("/")
        for mount in container.get("Mounts",[]):
            if mount.get("Type")=="volume" and mount.get("Name"):
                volume_mounts.setdefault(mount["Name"],[]).append(
                    (cname,bool(container.get("State",{}).get("Running")))
                )

    already_stopped=set()
    deferred_success=False
    try:
        # Pause all containers that could write to a named volume before the
        # privileged archive traverses the actual host mountpoint.
        for volume,mounts in volume_mounts.items():
            for cname,is_running in mounts:
                if is_running and cname not in already_stopped:
                    if control: control.check()
                    before_stop(cname)
                    rc,_,err=command(["docker","stop","--time","30",cname],90)
                    if rc!=0:
                        raise RuntimeError(
                            f"The container {cname}, which uses the volume {volume}, cannot be stopped. "
                            f"The consistent backup is cancelled: {err}"
                        )
                    already_stopped.add(cname)

        # Bind-only containers are also paused while their host paths are archived.
        for cname in sorted(bind_containers):
            if cname in already_stopped:
                continue
            if control: control.check()
            before_stop(cname)
            rc,_,err=command(["docker","stop","--time","30",cname],90)
            if rc!=0:
                raise RuntimeError(
                    f"The Docker container {cname}, which uses a bind mount, cannot be stopped. "
                    f"The consistent backup is cancelled: {err}"
                )
            already_stopped.add(cname)
        deferred_success=True
    finally:
        # On error restart now. On success the caller restarts after the tar
        # archive has captured the named volumes and bind sources.
        if not (defer_restart and deferred_success):
            for cname in sorted(already_stopped):
                rc,_,err=command(["docker","start",cname],90)
                if rc!=0:
                    warnings.append(f"The container {cname} cannot be started again: {err}")

    (droot/"volumes.txt").write_text("\n".join(volume_map)+"\n",encoding="utf-8")
    return {"images_saved":len(saved),"volumes_exported":len(exported),
            "volumes_inventoried":len(docker["volumes"]),"warnings":warnings,
            "containers_stopped":sorted(already_stopped) if defer_restart else []}


def start_privileged_archive_session(callback=None):
    """Authenticate with PolicyKit immediately and hold the root helper open."""
    helper=Path(__file__).with_name("privileged_archive.py")
    if not helper.is_file():
        raise RuntimeError("Privileged archive helper not found.")
    if not shutil.which("pkexec"):
        raise RuntimeError("pkexec/PolicyKit is not available; a complete copy of the system files is impossible.")
    progress(callback,
             "Administrator authentication first — the analysis will start once it is accepted…",
             0.005)
    proc=subprocess.Popen(
        ["pkexec","/usr/bin/python3","-I","-B",str(helper),"--session"],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
        text=True,errors="replace",bufsize=1
    )
    ready=proc.stdout.readline().strip() if proc.stdout else ""
    if ready!="READY":
        stderr=proc.stderr.read().strip() if proc.stderr else ""
        rc=proc.wait()
        if proc.stdout: proc.stdout.close()
        if proc.stderr: proc.stderr.close()
        if rc in (126,127) and "not authorized" not in stderr.lower():
            raise RuntimeError("Administrator authentication cancelled or refused. No data was copied.")
        detail=stderr or ("Administrator authentication cancelled." if rc else
                          "The privileged helper did not open its session.")
        raise RuntimeError("Administrator authentication impossible: "+detail)
    progress(callback,"Administrator rights granted; starting the analysis…",0.01)
    return proc


def send_to_session(proc,line):
    """Send one line to the root helper; False when it is no longer there."""
    try:
        proc.stdin.write(line+"\n")
        proc.stdin.flush()
        return True
    except (AttributeError,OSError,ValueError):
        return False


def guard_session(proc,folders,containers):
    """Tell the helper what to undo if this program disappears."""
    if proc is not None:
        send_to_session(proc,json.dumps({"guard":{
            "folders":[str(item) for item in folders],"containers":list(containers),
            "owner_uid":os.getuid(),"owner_gid":os.getgid(),
        }}))


def close_privileged_archive_session(proc):
    """End the root helper in good order: this program has cleaned up by itself."""
    if proc is None:
        return
    if proc.poll() is None:
        send_to_session(proc,"DONE")
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
        for stream in (proc.stdout,proc.stderr):
            if stream:
                stream.close()
    except subprocess.TimeoutExpired:
        # A root process cannot be signalled from here: it ends by itself once
        # its input is closed. Never turn that into an error of the creation.
        for stop in (proc.terminate,proc.kill):
            try:
                stop()
                proc.wait(timeout=3)
                return
            except PermissionError:
                return
            except subprocess.TimeoutExpired:
                continue


def create_archive_as_root(stage, roots, archive, warnings_path, callback=None,
                           total_files=1, compression="standard", session=None,
                           selection=None, control=None):
    """Ask the root helper for the archive and follow its progress.

    selection completes the request: home, raw_roots, links, system_reference.
    """
    if compression not in COMPRESSION_PROFILES:
        raise RuntimeError("Unknown compression profile.")
    control=control or BackupControl()
    owns_session=session is None
    proc=start_privileged_archive_session(callback) if owns_session else session
    if proc.poll() is not None:
        raise RuntimeError("The administrator session opened beforehand ended before the archive.")
    request={
        **(selection or {}),
        "guarded":True,
        "stage":str(stage),"roots":[str(x) for x in roots],
        "archive":str(archive),"warnings":str(warnings_path),
        "owner_uid":os.getuid(),"owner_gid":os.getgid(),
        "compression":compression,
    }
    try:
        if not send_to_session(proc,json.dumps(request)):
            raise RuntimeError("The administrator session opened beforehand is no longer available.")
        result,failure=None,""
        with control.on_cancel(lambda:send_to_session(proc,"CANCEL")):
            if control.cancelled:
                send_to_session(proc,"CANCEL")
            for line in proc.stdout:
                line=line.strip()
                if line.startswith("PROGRESS|"):
                    fields=line.split("|",3)
                    try:
                        files_done=int(fields[1])
                    except (ValueError,IndexError):
                        continue
                    progress(callback,
                             f"{compression} archive: {files_done:,} files",
                             0.58+min(0.28,0.28*files_done/max(1,total_files)))
                elif line.startswith("FLUSHING|"):
                    progress(callback,"Finishing the writing on the disk: may take a while on a slow medium…",0.87)
                elif line.startswith("RESULT|"):
                    result=json.loads(line[7:])
                    break
                elif line.startswith("ERROR|"):
                    failure=str(json.loads(line[6:]))
                    break
                elif line.startswith("CANCELLED|"):
                    break
        control.check()
        if failure:
            raise RuntimeError("Archive impossible: "+failure)
        if result is None:
            stderr=proc.stderr.read().strip() if proc.stderr else ""
            proc.wait()
            raise RuntimeError("Administrator archive impossible: "
                               +(stderr or "the privileged helper stopped without an answer."))
        return result
    finally:
        if owns_session:
            close_privileged_archive_session(proc)


def choose_stage_folder(needed):
    """Create the preparation folder where the Docker images really fit.

    Refuses with a clear message before anything is stopped or written.
    """
    needed=int(needed*1.05)+256*1024*1024
    best=None
    for folder in dict.fromkeys((tempfile.gettempdir(),"/var/tmp")):
        try:
            free=shutil.disk_usage(folder).free
            if not os.access(folder,os.W_OK):
                continue
        except OSError:
            continue
        if free>=needed:
            return Path(tempfile.mkdtemp(prefix="mint-migration-stage-",dir=folder))
        if best is None or free>best[1]:
            best=(folder,free)
    detail=f"{human_bytes(best[1])} free in {best[0]}" if best else "no usable temporary folder"
    raise RuntimeError(
        f"Not enough space to prepare the Docker images: {human_bytes(needed)} needed, {detail}. "
        "Free some space or untick Docker. No container was stopped and nothing was copied."
    )


def forget_cached_copy(path):
    """Ask the system to forget the copy it keeps in memory, so that the check reads the disk.

    The archive was written just before: without this, a disk that lost data could pass the check.
    Only possible once the file has really been written (privileged_archive.flush_to_disk).
    """
    try:
        with open(path,"rb") as stream:
            os.posix_fadvise(stream.fileno(),0,0,os.POSIX_FADV_DONTNEED)
        return True
    except OSError:
        return False


def flush_package(folder):
    """Write every file of the package on the disk itself: “created” must survive an unplugged disk."""
    folder=Path(folder)
    for path in [*sorted(item for item in folder.rglob("*") if not item.is_symlink()),folder,folder.parent]:
        try:
            fd=os.open(path,os.O_RDONLY|os.O_CLOEXEC|os.O_NONBLOCK)
        except OSError:
            continue
        try:
            privileged_archive.flush_to_disk(fd)
        except OSError as exc:
            raise RuntimeError(f"The destination disk could not save {path}: {exc}") from exc
        finally:
            os.close(fd)


def verify_archive(archive,codec,control=None,callback=None):
    """Check the finished archive exactly as the new computer will; return its SHA-256.

    First the restore check shipped in the package, then GNU tar, fed while the
    checksum is computed. No time limit: a slow disk is not a broken archive.
    """
    control=control or BackupControl()
    forget_cached_copy(archive)
    progress(callback,"Check: restore pre-check…",0.89)
    rc,out,err=control.run([
        "/usr/bin/python3","-I","-B",Path(__file__).with_name("restore_preflight.py"),archive,codec])
    if rc!=0:
        raise RuntimeError("Archive unreadable, or refused by the restore pre-check: "
                           +((err or out).strip()[-1000:] or f"code {rc}"))
    digest=hashlib.sha256()
    total=max(1,archive.stat().st_size)
    done=0
    with tempfile.TemporaryFile() as errors, archive.open("rb") as stream:
        proc=subprocess.Popen(
            ["tar","--zstd" if codec=="zstd" else "--xz","--warning=no-unknown-keyword","-tf","-"],
            stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=errors)
        try:
            with control.on_cancel(proc.terminate):
                listening=True
                for chunk in iter(lambda:stream.read(4*1024*1024),b""):
                    control.check()
                    digest.update(chunk)
                    if listening:
                        try: proc.stdin.write(chunk)
                        except BrokenPipeError: listening=False
                    done+=len(chunk)
                    progress(callback,f"Checking the archive: {human_bytes(done)} of {human_bytes(total)}",
                             0.90+0.05*done/total)
                try: proc.stdin.close()
                except BrokenPipeError: pass
                rc=proc.wait()
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait()
        control.check()
        if rc!=0:
            errors.seek(0)
            raise RuntimeError("Invalid TAR structure: "+errors.read().decode("utf-8","replace")[-800:])
    return digest.hexdigest()


WARNING_KINDS = {
    "absent": "not copied: cannot be read, or file gone",
    "incomplete": "copied in part: content shortened or unreadable during the copy",
    "changed": "changed during the copy",
    "special": "sockets or devices, without data to copy",
    "mount": "mount points, content not copied",
    "link": "relative links converted to absolute links",
    "attribute": "with an extended attribute or an ACL not taken over",
    "docker": "Docker remarks",
    "other": "other remarks",
}


def count_warnings(warnings):
    """Number of copy warnings of each kind, in the order of WARNING_KINDS."""
    counts = {}
    for item in warnings:
        kind = item.get("kind") if item.get("kind") in WARNING_KINDS else "other"
        counts[kind] = counts.get(kind, 0) + 1
    return {kind: counts[kind] for kind in WARNING_KINDS if kind in counts}


def essential_failures(warnings, report, plan, options):
    """Chosen data that is not in the archive, or not usable there: [{"what","path","kind","error"}].

    A copy remark can be harmless (a socket, a file deleted meanwhile). These are not: the disk or
    the firmware of a virtual machine, a Docker volume, a whole chosen folder, a file the disk could
    not read, and what the analysis could not find out about them. The result must say so first.
    """
    found, seen = [], set()

    def add(what, path, kind, error):
        if (what, path) not in seen:
            seen.add((what, path))
            found.append({"what": what, "path": str(path), "kind": kind, "error": str(error)})

    def places(path):
        return {str(path), os.path.realpath(path)}

    vm = report.get("virtual_machines") or {} if options.get("vm_disks") else {}
    docker = report.get("docker") or {} if options.get("docker_images") else {}
    owners = []
    for key, label in (("disk_files", "disk"), ("firmware_files", "UEFI NVRAM"),
                       ("tpm_state_dirs", "TPM state"), ("backing_files", "base disk")):
        for item in vm.get(key, []):
            if item.get("path"):
                owners.append((places(item["path"]), f"{label} of the VM {item.get('guest', '')}"))
    for item in docker.get("volume_inspect", []):
        if item.get("Mountpoint"):
            owners.append((places(item["Mountpoint"]), f"Docker volume {item.get('Name', '')}"))
    binds = [(places(mount["Source"]), f"data of the Docker container {container.get('Name', '').lstrip('/')}")
             for container in docker.get("container_inspect", []) for mount in container.get("Mounts") or []
             if mount.get("Type") == "bind" and mount.get("Source")]
    measured = {place: item for item in plan.get("by_root", []) if isinstance(item, dict)
                for place in places(item.get("path", ""))}
    linked = {place for path in plan.get("linked_from") or {} for place in places(path)}
    roots = {place for path in plan.get("paths", []) for place in places(path)}
    for warning in warnings:
        kind, path, cause = warning.get("kind"), str(warning.get("path", "")), warning.get("cause", "")
        if kind not in ("absent", "incomplete", "changed"):
            continue
        what = next((label for folders, label in owners if _inside(path, folders)), "")
        if not what and kind != "changed":
            what = next((label for folders, label in binds
                         if path in folders or (cause == "io" and _inside(path, folders))), "")
        if not what and kind == "absent" and path in roots:
            size = measured.get(path, {})
            # A file the user deleted since the analysis is no loss; a folder that is no longer there may
            # be a disk that is not mounted.
            if cause != "vanished" or path in linked or int(size.get("files", 0) or 0) > 1:
                what = "chosen item, missing entirely"
        if not what and cause == "io":
            what = "read error of the disk"
        if what:
            add(what, path, kind, warning.get("error", ""))
    for item in vm.get("uncopied_disks", []):
        add(f"disk of the VM {item.get('guest', '')}", item.get("source", ""), "absent",
            f"disk of type {item.get('type', '?')}, which is not a file: to be copied separately")
    for item in list(vm.get("failures", [])) + list(docker.get("failures", [])):
        add(item["what"], item["tool"], "other", "question without an answer during the analysis: " + item["error"])
    for item in (report.get("docker_export") or {}).get("disturbed", []):
        add(item["what"], item["path"], item["kind"], item["error"])
    return found


def final_not_included(planned, privileged_result):
    """Complete the planned list with what the root helper really left out."""
    found = {item["path"]: dict(item) for item in planned}
    extra = [(str(path), str(reason)) for path, reason in privileged_result.get("exclusions", [])]
    reference = privileged_result.get("system_reference") or {}
    extra += [(item["path"], item["reason"]) for item in reference.get("not_copied", [])]
    unknown = {path: reason for path, reason in extra if path not in found}
    sizes = allocated_sizes(unknown)
    for path, reason in unknown.items():
        found[path] = {"path": path, "reason": reason, "bytes": sizes.get(path)}
    return sorted(found.values(), key=lambda item: (item.get("category") is None, -(item.get("bytes") or 0), item["path"]))


def create_backup(destination, options=None, progress_callback=None,
                  precomputed_report=None, migration_inventory=None, control=None):
    control = control or BackupControl()
    options = options or {}
    dest = Path(destination).expanduser().resolve()
    if not dest.exists() or not dest.is_dir():
        raise RuntimeError("The destination must be an existing folder.")
    fs = filesystem_type(dest)
    if fs in FAT32_FILESYSTEMS:
        raise RuntimeError(
            "FAT32 destination not suitable: this file system limits each file to less than 4 GiB, "
            "while the migration is created in a single archive. Use a stick or a disk "
            "formatted in exFAT, NTFS or ext4. No data was copied."
        )
    if dest == HOME.resolve() or HOME.resolve() in dest.parents:
        raise RuntimeError("Choose an external disk, outside the home folder, to avoid a recursive archive.")
    profile_key = options.get("compression_profile", "standard")
    if profile_key not in COMPRESSION_PROFILES:
        raise RuntimeError("Unknown compression profile.")

    # Prefer the completed startup inventory supplied by the GUI. This avoids
    # a second package/desktop/system scan when the user presses Create.
    if isinstance(precomputed_report, dict) and isinstance(migration_inventory, dict):
        progress(progress_callback, "Preparing from the initial inventory…", 0.02)
        report = copy.deepcopy(precomputed_report)
        report["source_home"] = str(HOME)
        report["migration_options"] = dict(options)
        report["not_included"] = not_included(migration_inventory, options)
        for item in report["not_included"]:
            if item["reason"].startswith(("other disk", "network share", "separately mounted folder",
                                          "encrypted folder open here")) \
                    and Path(item["path"]) in (dest, *dest.parents):
                item["reason"] += " (this package is saved there)"
        plan = summarize_migration_inventory(migration_inventory, options)
        source_roots = list(plan.get("paths", []))
        plan["by_root"] = list(plan.get("by_root", []))
        plan["unreadable"] = int(plan.get("unreadable", 0) or 0)
        plan["symlinks"] = sum(int(item.get("symlinks", 0) or 0) for item in plan["by_root"])
        plan["warnings"] = [
            "Estimate of the space based on the uncompressed sizes of the initial inventory.",
            "The files created or changed since the initial analysis are read again for the archive.",
        ]
        plan["docker_estimate"] = (
            migration_inventory.get("docker_estimate", {})
            if options.get("docker_images", False) else {}
        )
        docker_meta = migration_inventory.get("docker_meta", {})
        vm_meta = migration_inventory.get("vm_meta", {})
        root_options = dict(options)
        root_options["system_profile"] = report.get("system_profile", {})
        # The cached path set is authoritative for this operation. No call to
        # scan_system(), backup_plan(), backup_roots(), Docker, libvirt or xdg-user-dir.
    else:
        progress(progress_callback, "Checking the extent of the selected data…", 0.02)
        docker_meta = (
            docker_inventory()
            if options.get("docker_images", False) and shutil.which("docker")
            else None
        )
        vm_meta = vm_inventory() if options.get("vm_disks", False) else None
        source_roots = backup_roots(options, docker_meta=docker_meta, vm_meta=vm_meta)
        plan = None

    for source_root in source_roots:
        source_path = Path(source_root).resolve(strict=False)
        if dest == source_path or source_path in dest.parents:
            raise RuntimeError(
                f"The destination {dest} is inside an included source folder ({source_path}). "
                "Choose a place outside the backed-up folders, to avoid a recursive archive."
            )

    if plan is None:
        plan = backup_plan(
            options,
            lambda message, fraction: progress(
                progress_callback, message, 0.02 + fraction * 0.28
            ),
            roots=source_roots,
            docker_meta=docker_meta,
            vm_meta=vm_meta,
            benchmark_compression_estimate=False,
        )
        # Refuse insufficient space before starting the longer software scan.
        # Legacy callers supplying a synthetic benchmark plan remain supported.
        early_minimum = int(plan.get("required_free_bytes", 0) or 0)
        if not early_minimum:
            early_estimate = plan.get("compression_estimates", {}).get(profile_key, {})
            early_minimum = int(early_estimate.get("required_free_bytes", 0) or 0)
        early_free = shutil.disk_usage(dest).free
        if early_minimum and early_free < early_minimum:
            required_text = plan.get("required_free_human") or early_estimate.get(
                "required_free_human", human_bytes(early_minimum)
            )
            raise RuntimeError(
                f"Not enough free space: {human_bytes(early_free)} available; "
                f"selected data {plan.get('human_size', 'unknown size')}; "
                f"careful need {required_text}."
            )
        # Only standalone/non-GUI callers need a fresh scan. The GTK workflow
        # always supplies the already captured report and data inventory.
        report = scan_system(lambda message, fraction: progress(
            progress_callback, message, 0.31 + fraction * 0.20
        ))
        report["source_home"] = str(HOME)
        report["migration_options"] = dict(options)
        root_options = dict(options)
        root_options["system_profile"] = report.get("system_profile", {})
        source_roots = backup_roots(
            root_options,
            docker_meta=report.get("docker", {}),
            vm_meta=report.get("virtual_machines", {}),
            software_catalog=report.get("software_catalog", {}),
        )
        if {str(Path(x).resolve(strict=False)) for x in source_roots} != {
            str(Path(x).resolve(strict=False)) for x in plan.get("paths", [])
        }:
            plan = backup_plan(
                options,
                lambda message, fraction: progress(
                    progress_callback, message, 0.51 + fraction * 0.12
                ),
                roots=source_roots,
                docker_meta=report.get("docker", {}),
                vm_meta=report.get("virtual_machines", {}),
                benchmark_compression_estimate=False,
            )
        plan["by_root"] = list(plan.get("by_root", []))
        left_out = other_home_entries()[1] if options.get("other_home", True) else []
        sizes = allocated_sizes(path for path, _reason in left_out)
        report["not_included"] = [
            {"path": path, "reason": reason, "bytes": sizes.get(path)} for path, reason in left_out]

    profile = COMPRESSION_PROFILES[profile_key]
    free = shutil.disk_usage(dest).free
    minimum = int(plan.get("required_free_bytes", 0) or 0)
    if free < minimum:
        raise RuntimeError(
            f"Not enough free space: {human_bytes(free)} available; "
            f"selected data {plan['human_size']} (uncompressed estimate), "
            f"careful need {plan['required_free_human']} (25% margin + 512 MB reserve)."
        )

    # File-backed VM disks must be quiescent. A qcow2 copied while its guest is
    # running can be internally inconsistent even when the TAR is readable.
    vm_archive_states = {}
    vm_archive_checked_at = ""
    if options.get("vm_disks", False) and vm_meta:
        vm_archive_states = verify_vm_disks_quiescent(vm_meta)
        verify_vm_has_no_saved_memory(vm_meta)
        verify_no_unknown_guest_running(vm_meta, plan["paths"])
        vm_archive_checked_at = datetime.now().astimezone().isoformat(timespec="seconds")

    # Without an answer from Docker, its volumes could be copied while they change: said before the password.
    if options.get("docker_images", False):
        refresh_running_containers(report.get("docker", {}))

    # Privileged authorization is delayed until the complete plan fits.
    control.check()
    images_bytes = int((plan.get("docker_estimate") or {}).get("images_bytes", 0) or 0)
    stage = choose_stage_folder(images_bytes if options.get("docker_images", False) else 0)
    out = None
    stopped_containers, restarted = [], set()
    try:
        authorization_session=start_privileged_archive_session(progress_callback)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    def guard():
        guard_session(authorization_session, [item for item in (out, stage) if item], stopped_containers)

    def about_to_stop(name):
        stopped_containers.append(name)
        guard()

    def restart_containers():
        """Start again what this creation stopped, as soon as the copy is done; [{"name","error"}] of the rest.

        Twice: a container may need another one that is still stopped (shared network, database).
        """
        waiting, errors = stopped_containers[::-1], {}
        for _attempt in range(2):
            for name in list(waiting):
                rc, _, err = command(["docker", "start", name], 90)
                if rc == 0:
                    waiting.remove(name)
                else:
                    errors[name] = str(err).strip()[-300:] or f"code {rc}"
        restarted.update(set(stopped_containers) - set(waiting))
        stopped_containers.clear()
        guard()
        control.containers_to_restart += [{"name": name, "error": errors[name]} for name in waiting]
        return control.containers_to_restart

    try:
        control.check()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        folder = dest / f"Mint-Migration-{stamp}"
        # Created first, then ours: a folder made by another window is never put on the list of what
        # an interrupted creation deletes.
        try:
            folder.mkdir()
        except FileExistsError:
            raise RuntimeError(f"The folder {folder} already exists; start again in a few seconds.") from None
        out = folder
        guard()
        archive = out / f"mint-migration{profile['extension']}"
        partial_archive = out / (archive.name + ".partial")
    except BaseException:
        if out is not None:
            shutil.rmtree(out,ignore_errors=True)
        shutil.rmtree(stage, ignore_errors=True)
        close_privileged_archive_session(authorization_session)
        raise

    archive_verified = False
    package_complete = False
    try:
        progress(progress_callback, "Preparing the profile and the selection of the data…", 0.38)
        report["backup_plan"] = {k: v for k, v in plan.items() if k != "paths"}
        # The home directory itself is intentionally NOT an archive root.
        report["backup_plan"]["home_archive_path"] = ""
        measured_roots = {
            str(item.get("path", "")): item
            for item in plan.get("by_root", [])
            if isinstance(item, dict)
        }
        report["backup_plan"]["archive_roots"] = []
        for raw_root in plan["paths"]:
            raw_path = str(raw_root)
            measured = measured_roots.get(raw_path, {})
            report["backup_plan"]["archive_roots"].append({
                "source_path": raw_path,
                "archive_path": archive_member_path_for(raw_path, plan["paths"]),
                "category": classify_backup_root(raw_path, plan.get("docker_estimate", {})),
                "files": int(measured.get("files", 0) or 0),
                "directories": int(measured.get("directories", 0) or 0),
                "bytes": int(measured.get("bytes", 0) or 0),
                "symlinks": int(measured.get("symlinks", 0) or 0),
                "unreadable": int(measured.get("unreadable", 0) or 0),
                "linked_from": plan.get("linked_from", {}).get(raw_path, ""),
            })
        report["compression"] = {
            "profile": profile_key, "label": profile["label"],
            "codec": profile["codec"], "level": profile["level"],
            "estimate": None, "benchmark": None,
            "sizing_method": "size of the uncompressed data, without a benchmark",
        }
        restart_failures = []
        if options.get("docker_images", False):
            refresh_running_containers(report.get("docker", {}))
        try:
            docker_result = export_docker(
                stage, report, progress_callback, options,
                defer_restart=True, planned_roots=plan["paths"],
                control=control, before_stop=about_to_stop,
            )
            for name in docker_result.get("containers_stopped", []):
                if name not in stopped_containers:
                    stopped_containers.append(name)
            if vm_archive_states:
                vm_archive_states = verify_vm_archive_state_unchanged(vm_meta, vm_archive_states)
                vm_archive_checked_at = datetime.now().astimezone().isoformat(timespec="seconds")
                report.setdefault("virtual_machines", {})["archive_state"] = {
                    "guests": vm_archive_states,
                    "checked_at": vm_archive_checked_at,
                    "policy": "all the guests that have a disk file are shut off",
                }
                vm_state_file = stage / "migration" / "virtual-machines" / "archive-state.json"
                vm_state_file.parent.mkdir(parents=True, exist_ok=True)
                vm_state_file.write_text(
                    json.dumps(report["virtual_machines"]["archive_state"], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            report["docker_export"] = docker_result
            write_metadata(stage, report)
            progress(progress_callback, f"Creating the unencrypted archive ({profile['label']})…", 0.56)
            warnings_path = out / "COPY_WARNINGS.json"
            compression_started = time.perf_counter()
            if vm_archive_states:
                vm_archive_states = verify_vm_archive_state_unchanged(vm_meta, vm_archive_states)
            if authorization_session is None:
                privileged_result = create_archive_as_root(
                    stage, plan["paths"], partial_archive, warnings_path, progress_callback,
                    plan["files"], profile_key
                )
            else:
                privileged_result = create_archive_as_root(
                    stage, plan["paths"], partial_archive, warnings_path, progress_callback,
                    plan["files"], profile_key, session=authorization_session,
                    control=control, selection={
                        "home": str(HOME.resolve(strict=False)),
                        "raw_roots": plan.get("raw_roots", []),
                        "links": plan.get("links", []),
                        **({"system_reference": {"user": getpass.getuser(),
                                                 "home": str(HOME.resolve(strict=False))}}
                           if options.get("system_config", True) else {}),
                    },
                )
            missing_volume_roots = [
                item for item in report.get("docker", {}).get("volume_inspect", [])
                if item.get("Mountpoint") and not any(
                    Path(item["Mountpoint"]) == Path(root) or
                    Path(root) in Path(item["Mountpoint"]).parents
                    for root in plan["paths"]
                )
            ]
            if missing_volume_roots:
                raise RuntimeError(
                    "One or more Docker mount points are missing from the archive plan: "
                    + ", ".join(item.get("Name", "?") for item in missing_volume_roots)
                )

            compression_elapsed = time.perf_counter() - compression_started
            if vm_archive_states:
                vm_archive_states = verify_vm_archive_state_unchanged(vm_meta, vm_archive_states)
            if options.get("vm_disks", False) and vm_meta:
                verify_no_unknown_guest_running(vm_meta, plan["paths"])
            docker_result["disturbed"] = restarted_during_copy(stopped_containers)
        except Exception as exc:
            # A container that does not come back must be named, whatever stopped the creation.
            stuck = restart_containers()
            if not stuck:
                raise
            raise (BackupCancelled if isinstance(exc, BackupCancelled) else RuntimeError)(
                f"{exc}\n{containers_down_text(stuck)}") from exc
        finally:
            # The copy is finished, or has failed: the services come back now,
            # without waiting for the verification.
            restart_containers()
        progress(progress_callback,
                 f"Archive finished: {privileged_result.get('files', 0):,} files read with administrator rights",
                 0.88)
        checksum = verify_archive(partial_archive, profile["codec"], control, progress_callback)
        # The payload is known-good only after these checks. Publish it with one
        # same-directory rename so readers never see a partial final name.
        control.check()
        partial_archive.replace(archive)
        archive_verified = True
        copy_warnings = json.loads(warnings_path.read_text(encoding="utf-8")) if warnings_path.exists() else []
        # Browser and mail databases that changed while they were read: named, never trusted.
        profile_changes = open_applications.changed_profile_files(copy_warnings, HOME)
        for docker_warning in docker_result.get("warnings", []):
            copy_warnings.append({"path": "Docker", "error": str(docker_warning), "kind": "docker"})
        missing = final_not_included(report.get("not_included", []), privileged_result)
        essential = essential_failures(copy_warnings, report, plan, options)
        inventory_failures = report.get("inventory_failures") or []
        system_reference = privileged_result.get("system_reference") or {}
        info_dir = out / "RESTORE-INFO"
        info_dir.mkdir()
        # New packages intentionally ship only the Remote Desktop reconstruction
        # flow. The old local fusion script remains available solely to retrofit
        # legacy archives; it is never generated for a 0.6 package.
        menu_helper = restore_package_tools.menu_script()
        (out / "RESTORE.sh").write_text(menu_helper, encoding="utf-8")
        (out / "RESTORE.sh").chmod(0o755)
        chatgpt_helper = restore_package_tools.chatgpt_script(archive.name, stamp)
        (info_dir / "RESTORE-CHATGPT.sh").write_text(chatgpt_helper, encoding="utf-8")
        (info_dir / "RESTORE-CHATGPT.sh").chmod(0o755)
        (info_dir / "CHATGPT-RESTORE-PROMPT.md").write_text(
            restore_package_tools.prompt_file(), encoding="utf-8"
        )
        (info_dir / "RESTORE-GUIDE.md").write_text(
            restore_package_tools.guide_file(), encoding="utf-8"
        )
        write_json(info_dir / "NOT-INCLUDED.json", missing)
        write_text(info_dir / "NOT-INCLUDED.md", apt_profile.mask_credentials(not_included_markdown(missing, [
            {"path": item["path"], "reason": item["error"]} for item in copy_warnings
            if item.get("kind") in ("absent", "special", "mount", "incomplete")
        ], profile_changes, essential, inventory_failures)))
        shutil.copy2(stage / "migration" / "RESTORE-CATALOG.json",
                     info_dir / "RESTORE-CATALOG.json")
        shutil.copy2(stage / "migration" / "RESTORE-CATALOG.md",
                     info_dir / "RESTORE-CATALOG.md")
        software_markdown=stage / "migration" / "software" / "SOFTWARE-CATALOG.md"
        if not software_markdown.is_file():
            software_markdown.parent.mkdir(parents=True,exist_ok=True)
            software_markdown.write_text(
                "# Software catalogue\n\n"
                "Detailed software catalogue missing from this test package or from this version. "
                "Install the applications again from the available manifests and check "
                "their publishers before any local transfer.\n",
                encoding="utf-8",
            )
        shutil.copy2(software_markdown,info_dir / "SOFTWARE-CATALOG.md")
        (info_dir / "DESKTOP-COMMANDER-SETUP.md").write_text(
            restore_assistant.desktop_commander_setup_guide(), encoding="utf-8"
        )
        (info_dir / "DESKTOP-COMMANDER-SETUP-PROMPT.md").write_text(
            restore_assistant.desktop_commander_setup_prompt(), encoding="utf-8"
        )
        # Versions of Desktop Commander and Node.js here, so the new computer installs the same ones.
        write_json(info_dir / "DESKTOP-COMMANDER-SOURCE.json", restore_package_tools.desktop_commander_source(HOME))
        shutil.copy2(Path(__file__).with_name("restore_preflight.py"),
                     info_dir / "RESTORE-PREFLIGHT.py")
        for script_path in (
            out / "RESTORE.sh",
            info_dir / "RESTORE-CHATGPT.sh",
        ):
            rc, _, err = command(["bash", "-n", str(script_path)], 10)
            if rc:
                raise RuntimeError(f"Invalid script {script_path.name}: {err}")
        preflight_check = command([
            sys.executable, "-c",
            "import ast,pathlib,sys; ast.parse(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))",
            str(info_dir / "RESTORE-PREFLIGHT.py"),
        ], 10)
        if preflight_check[0]:
            raise RuntimeError("Invalid Python pre-check: " + preflight_check[2])
        (info_dir / "README.txt").write_text(
            restore_package_tools.quick_readme(profile["label"], archive.name),
            encoding="utf-8"
        )
        size = archive.stat().st_size
        write_json(info_dir / "COPY_WARNINGS.json", copy_warnings)
        # The privileged archiver initially writes warnings beside the archive;
        # keep the final package root limited to the launcher, payload and info dir.
        warnings_path.unlink(missing_ok=True)
        result = {
            "directory": str(out), "archive": str(archive), "archive_size": size,
            "archive_size_human": human_bytes(size), "source_files": plan["files"],
            "source_size": plan["bytes"], "source_size_human": plan["human_size"],
            "compression_profile": profile_key, "compression_label": profile["label"],
            "compression_codec": profile["codec"], "estimated_archive_size": None,
            "estimated_archive_size_human": "Not estimated",
            "estimated_compression_duration": "Not estimated",
            "actual_archive_seconds": round(compression_elapsed, 1),
            "actual_archive_duration": human_duration(compression_elapsed),
            "compression_benchmark": None,
            "compression_sample": None,
            "required_free_bytes": minimum,
            "required_free_human": plan["required_free_human"],
            "sha256": checksum, "verified": True, "encrypted": False, "docker": docker_result,
            "vm_disk_state_verified": bool(vm_archive_states),
            "vm_guest_states_at_archive": vm_archive_states,
            "vm_state_checked_at": vm_archive_checked_at,
            "copy_warnings": len(copy_warnings),
            "warnings_by_kind": count_warnings(copy_warnings),
            "profile_changes": profile_changes,
            # "verified" speaks of the archive; these say whether what was chosen is really in it.
            "essential_failures": essential,
            "essential_data_complete": not essential,
            "inventory_failures": inventory_failures,
            # The state of this computer, not of the package: what it holds was read while they were stopped.
            "containers_to_restart": control.containers_to_restart + still_down(restarted),
            "not_included": len(missing),
            "not_included_bytes": sum(item.get("bytes") or 0 for item in missing),
            "not_included_totals": not_included_totals(missing),
            "system_files_copied": len(system_reference.get("items", [])),
            "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        write_json(info_dir / "manifest-summary.json", result)
        (info_dir / "SHA256SUMS.txt").write_text(
            restore_package_tools.package_checksums(out, archive.name, checksum),
            encoding="utf-8"
        )
        progress(progress_callback, "Writing the last files on the disk…", 0.98)
        flush_package(out)
        package_complete = True
        progress(progress_callback, "Unencrypted package created and checked.", 1.0)
        return result
    except BaseException as exc:
        if archive_verified and not package_complete and not isinstance(exc, BackupCancelled):
            # Keep a verified payload if a later sidecar, launcher or
            # packaging step fails. Mark the package unusable and
            # remove its checksum manifest so RESTORE.sh cannot run it.
            try:
                info_dir = out / "RESTORE-INFO"
                if info_dir.is_dir() and not info_dir.is_symlink():
                    summary_path = info_dir / "manifest-summary.json"
                    if summary_path.is_file() and not summary_path.is_symlink():
                        try:
                            summary = json.loads(summary_path.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            summary = {}
                        summary["verified"] = False
                        summary["complete"] = False
                        summary["status"] = "incomplete"
                        summary["incomplete_reason"] = str(exc)[:2000]
                        summary_path.write_text(
                            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
                        )
                    (info_dir / "SHA256SUMS.txt").unlink(missing_ok=True)
                incomplete = out / "INCOMPLETE.txt"
                incomplete.write_text(
                    "INCOMPLETE PACKAGE — DO NOT RESTORE\n\n"
                    "The archive passed the checks of the compression and of the TAR structure, "
                    "but a later finishing step failed. The restore launcher "
                    "must remain unusable until the package is finished again.\n\n"
                    f"Archive kept: {archive.name}\n"
                    f"Reason: {exc}\n",
                    encoding="utf-8",
                )
                partial_archive.unlink(missing_ok=True)
            except Exception as preservation_error:
                print(
                    "WARNING: checked archive kept, but the package could only be marked as incomplete "
                    f"in part: {preservation_error}",
                    file=sys.stderr,
                )
        else:
            shutil.rmtree(out, ignore_errors=True)
        raise
    finally:
        close_privileged_archive_session(authorization_session)
        shutil.rmtree(stage, ignore_errors=True)

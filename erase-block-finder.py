#!/usr/bin/python3

"""
Estimate the erase-block size of a flash drive by measuring write bandwidth
at different block sizes after discarding and warming up the device.

The idea is that writes aligned to the erase-block size should be faster
than misaligned writes, creating a visible step in the bandwidth vs block size plot.
"""

import sys
import argparse
import subprocess
import tempfile
import json
import os
import stat
import textwrap

parser = argparse.ArgumentParser(description='Estimate flash drive erase-block size')
parser.add_argument('device',
                    help='Block device to test (e.g. /dev/nvme0n1). Caution: DESTRUCTIVE')
parser.add_argument('--max-bw', type=float, default=1e9,
                    help='Expected maximum bandwidth in B/s (default: 1GB/s)')
parser.add_argument('--test-time', type=int, default=30,
                    help='Measurement time per block size in seconds (default: 30)')
parser.add_argument('--warmup-multiplier', type=int, default=5,
                    help='Warmup writes = multiplier * device size (default: 5)')
parser.add_argument('--min-block-size', type=int, default=32*1024,
                    help='Minimum block size to test in bytes (default: 32KB)')
parser.add_argument('--max-block-size', type=int, default=8*1024*1024,
                    help='Maximum block size to test in bytes (default: 8MB)')
parser.add_argument('--fio-job-directory', type=str,
                    help='Directory to place fio job files (default: files will not be kept)')
parser.add_argument('--result-file', type=str, required=True,
                    help='Results file (JSON format)')
parser.add_argument('--plot-file', type=str,
                    help='Output plot file (PNG format)')
parser.add_argument('--disk-fraction', type=float, default=1.0,
                    help='Fraction of disk to use (0.0-1.0, default: 1.0)')

args = parser.parse_args()

if args.fio_job_directory and not os.path.exists(args.fio_job_directory):
    os.makedirs(args.fio_job_directory)

# Validate device is a block device
dev_stat = os.stat(args.device)
if not stat.S_ISBLK(dev_stat.st_mode):
    print(f"Error: {args.device} is not a block device", file=sys.stderr)
    sys.exit(1)

dev_major = os.major(dev_stat.st_rdev)
dev_minor = os.minor(dev_stat.st_rdev)
dev_path = f'/sys/dev/block/{dev_major}:{dev_minor}'

# Handle partitions - get parent device path
try:
    partition = int(open(f'{dev_path}/partition').read())
    dev_path = f'/sys/dev/block/{dev_major}:{dev_minor-partition}'
except:
    pass

# Get device size
device_size = int(open(f'{dev_path}/size').read()) * 512  # size is in 512-byte sectors
test_size = int(device_size * args.disk_fraction)

# Determine ioengine
ioengine = 'libaio'

print(f"Device: {args.device}")
print(f"Device size: {device_size / (1024**3):.2f} GB")
print(f"Test size: {test_size / (1024**3):.2f} GB ({args.disk_fraction*100:.0f}%)")
print(f"IO engine: {ioengine}")
print(f"Max expected bandwidth: {args.max_bw / (1024**3):.2f} GB/s")
print()

def format_size(size_bytes):
    """Format size in human readable form"""
    if size_bytes >= 1024*1024:
        return f"{size_bytes // (1024*1024)}MB"
    elif size_bytes >= 1024:
        return f"{size_bytes // 1024}KB"
    else:
        return f"{size_bytes}B"

def calculate_concurrency(block_size, max_bw):
    """
    Calculate appropriate concurrency.
    Target: around 1 + (1ms * max_bw / block_size)
    Bounded by min=2, max=64
    """
    target = 1 + (0.001 * max_bw / block_size)
    return max(2, min(64, int(target)))

def job_file_generator():
    """Generate job file handles"""
    counter = 0
    while True:
        if args.fio_job_directory:
            job_file_name = f'{args.fio_job_directory}/{counter:04}.fio'
            counter += 1
            yield open(job_file_name, 'w')
        else:
            yield tempfile.NamedTemporaryFile(mode='w', suffix='.fio', delete=False)

job_files = job_file_generator()

def run_fio(job_file, keep_results=False):
    """Run fio and return results"""
    job_file.flush()
    if keep_results and args.fio_job_directory:
        # Keep result file alongside job file
        result_file = job_file.name.replace('.fio', '.json')
        subprocess.check_call(['fio', '--output-format=json+', '--output', result_file, job_file.name])
        results = json.load(open(result_file))
        return results
    else:
        tmp_json = tempfile.NamedTemporaryFile(delete=False)
        try:
            subprocess.check_call(['fio', '--output-format=json+', '--output', tmp_json.name, job_file.name])
            results = json.load(open(tmp_json.name))
            return results
        finally:
            os.unlink(tmp_json.name)
            if not args.fio_job_directory:
                os.unlink(job_file.name)

def discard_device():
    """Discard (TRIM) the entire device"""
    print("Discarding entire device...")
    subprocess.check_call(['blkdiscard', args.device])
    print("Discard complete")

def run_warmup(block_size, concurrency):
    """
    Run warmup: random writes for warmup_multiplier * test_size
    """
    total_write_bytes = args.warmup_multiplier * test_size
    
    print(f"  Warming up: writing {total_write_bytes / (1024**3):.1f} GB...")
    
    job_file = next(job_files)
    job_file.write(textwrap.dedent(f'''\
        [global]
        filename={args.device}
        direct=1
        ioengine={ioengine}
        random_generator=tausworthe64
        randrepeat=0
        thread
        iomem=shmhuge
        size={test_size}

        [warmup]
        readwrite=randwrite
        blocksize={block_size}
        iodepth={concurrency}
        io_size={total_write_bytes}
        time_based=0
    '''))
    
    run_fio(job_file, keep_results=True)
    print("  Warmup complete")

def run_measurement(block_size, concurrency):
    """
    Run measurement: random writes for test_time seconds
    Returns bandwidth in bytes/second
    """
    print(f"  Measuring for {args.test_time} seconds...")
    
    job_file = next(job_files)
    job_file.write(textwrap.dedent(f'''\
        [global]
        filename={args.device}
        direct=1
        ioengine={ioengine}
        random_generator=tausworthe64
        randrepeat=0
        thread
        runtime={args.test_time}s
        time_based=1
        ramp_time=5
        iomem=shmhuge
        size={test_size}

        [measure]
        readwrite=randwrite
        blocksize={block_size}
        iodepth={concurrency}
    '''))
    
    results = run_fio(job_file)
    job = results['jobs'][0]
    bw_bytes = job['write']['bw_bytes']
    return bw_bytes

def generate_block_sizes():
    """Generate block sizes from max to min, halving each time"""
    size = args.max_block_size
    while size >= args.min_block_size:
        yield size
        size //= 2

def run_tests():
    """Run all tests and collect results"""
    results = []
    
    for block_size in generate_block_sizes():
        concurrency = calculate_concurrency(block_size, args.max_bw)
        
        print(f"Testing block size {format_size(block_size)} (concurrency={concurrency})")
        
        # Step 1: Discard
        discard_device()
        
        # Step 2: Warmup
        run_warmup(block_size, concurrency)
        
        # Step 3: Measure
        bw = run_measurement(block_size, concurrency)
        
        print(f"  Bandwidth: {bw / (1024**2):.1f} MB/s")
        print()
        
        results.append({
            'block_size': block_size,
            'block_size_human': format_size(block_size),
            'concurrency': concurrency,
            'bandwidth_bytes': bw,
            'bandwidth_mb_s': bw / (1024**2)
        })
    
    return results

def plot_results(results):
    """Generate plot of bandwidth vs block size"""
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        print("Warning: matplotlib not available, skipping plot generation")
        return
    
    block_sizes = [r['block_size'] for r in results]
    bandwidths = [r['bandwidth_mb_s'] for r in results]
    
    plt.figure(figsize=(10, 6))
    plt.plot(block_sizes, bandwidths, 'o-', linewidth=2, markersize=8)
    
    plt.xscale('log', base=2)
    plt.xlabel('Block Size')
    plt.ylabel('Bandwidth (MB/s)')
    plt.title(f'Write Bandwidth vs Block Size\n{args.device}')
    plt.grid(True, which='both', linestyle='--', alpha=0.5)
    
    # Custom x-axis labels
    plt.xticks(block_sizes, [format_size(bs) for bs in block_sizes], rotation=45)
    
    plt.tight_layout()
    
    if args.plot_file:
        plt.savefig(args.plot_file, dpi=150)
        print(f"Plot saved to {args.plot_file}")
    else:
        plt.show()

def main():
    print("=" * 60)
    print("Flash Drive Erase-Block Size Estimator")
    print("=" * 60)
    print()
    print("WARNING: This test is DESTRUCTIVE. All data on the device will be lost!")
    print()
    
    results = run_tests()
    
    # Save results
    output = {
        'device': args.device,
        'device_size': device_size,
        'test_size': test_size,
        'disk_fraction': args.disk_fraction,
        'max_bw': args.max_bw,
        'test_time': args.test_time,
        'warmup_multiplier': args.warmup_multiplier,
        'results': results
    }
    
    with open(args.result_file, 'w') as f:
        json.dump(output, f, indent=2)
    print(f"Results saved to {args.result_file}")
    
    # Print summary
    print()
    print("=" * 60)
    print("Summary")
    print("=" * 60)
    print(f"{'Block Size':<12} {'Bandwidth (MB/s)':<20}")
    print("-" * 32)
    for r in results:
        print(f"{r['block_size_human']:<12} {r['bandwidth_mb_s']:<20.1f}")
    
    # Generate plot
    plot_results(results)

if __name__ == '__main__':
    main()

"""Figure for the leakage benchmark (reads leak.json)."""
import json
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

D = '/tmp/topo_work'
j = json.load(open(f'{D}/leak.json'))
plt.rcParams.update({'font.family': 'serif', 'font.serif': ['DejaVu Serif'], 'font.size': 7,
                     'axes.titlesize': 7.5, 'axes.labelsize': 7, 'xtick.labelsize': 6.5,
                     'ytick.labelsize': 6.5, 'axes.linewidth': 0.5, 'pdf.fonttype': 42,
                     'xtick.major.width': 0.4, 'ytick.major.width': 0.4,
                     'xtick.major.size': 2, 'ytick.major.size': 2})
COL = {'product': '#c0392b', 'looks': '#1f5fa8'}
LAB = {'product': 'every detection counts', 'looks': 'one message per image'}
fig, axs = plt.subplots(1, 2, figsize=(3.5, 1.85), constrained_layout=True)
ax = axs[0]
for r in ('product', 'looks'):
    s = j['series'][r]['n_above_099']
    ax.plot(np.arange(1, len(s) + 1), s, color=COL[r], linewidth=1.0, label=LAB[r])
ax.set_xlabel('captures so far', labelpad=1)
ax.set_ylabel('objects', labelpad=1)
ax.set_title('(a) Existence above 0.99', pad=3)
ax.legend(fontsize=5.6, frameon=False, loc='upper left', handlelength=1.2)
ax.grid(True, color='0.9', linewidth=0.4); ax.set_axisbelow(True)
ax = axs[1]
xs = np.arange(4)
for r, off in (('product', -0.12), ('looks', 0.12)):
    for kind, mk in (('finer re-look', 'o'), ('same re-look', 's')):
        v = np.array([j['per_relook'][r].get(f'{kind} | prior looks {n}', {}).get('median_dlogit', np.nan)
                      for n in ('1', '2', '3', '4+')])
        if r == 'product':
            v[v == 0] = np.nan          # already at 1 in float32: saturated, not unmoved
        ax.plot(xs + off, np.maximum(v, 1e-3), mk, color=COL[r], ms=3.2,
                mfc=COL[r] if kind == 'finer re-look' else 'white', mew=0.7, linestyle='none')
ax.set_yscale('log'); ax.set_ylim(6e-4, 6)
ax.set_yticks([1e-3, 1e-2, 1e-1, 1]); ax.set_yticklabels(['0', '0.01', '0.1', '1']); ax.minorticks_off()
ax.set_xticks(xs); ax.set_xticklabels(['1', '2', '3', '4+'])
ax.set_xlabel('earlier looks at the object', labelpad=1)
ax.set_ylabel('median |change in log-odds|', labelpad=1)
ax.set_title('(b) Movement per re-look', pad=3)
ax.plot([], [], 'o', color='0.3', ms=3, label='finer zoom'); ax.plot([], [], 's', color='0.3', mfc='white', ms=3, label='same or coarser')
ax.legend(fontsize=5.6, frameon=False, loc='lower left', handlelength=0.8)
ax.grid(True, color='0.9', linewidth=0.4); ax.set_axisbelow(True)
fig.savefig(f'{D}/leakage.pdf', bbox_inches='tight', pad_inches=0.02)
fig.savefig(f'{D}/leakage.png', dpi=170, bbox_inches='tight', pad_inches=0.02)
print('wrote leakage.pdf')

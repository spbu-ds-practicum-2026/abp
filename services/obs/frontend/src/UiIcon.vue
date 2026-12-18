<script setup>
import {
  Activity, ArrowUpRight, Boxes, Check, ChevronRight, CircleAlert, Database, Download,
  FlaskConical, GitBranch, Layers3, List, Maximize, Minus, Network, Pause, Play, Plus, Power,
  Radio, RefreshCw, RotateCcw, Scan, Send, Server, ShieldCheck, SkipBack, SkipForward, Square,
  Terminal, Wallet, Waypoints, X, Zap,
} from "lucide-vue-next";

defineProps({ name: { type: String, required: true } });
const icons = {
  activity: Activity, "arrow-up-right": ArrowUpRight, boxes: Boxes, check: Check,
  "chevron-right": ChevronRight, "circle-alert": CircleAlert, database: Database,
  download: Download, "flask-conical": FlaskConical, "git-branch": GitBranch,
  "layers-3": Layers3, list: List, maximize: Maximize, minus: Minus, network: Network,
  pause: Pause, play: Play, plus: Plus, power: Power, radio: Radio, "refresh-cw": RefreshCw,
  "rotate-ccw": RotateCcw, scan: Scan, send: Send, server: Server, "shield-check": ShieldCheck,
  "skip-back": SkipBack, "skip-forward": SkipForward, square: Square, terminal: Terminal,
  wallet: Wallet, waypoints: Waypoints, x: X, zap: Zap,
};
</script>

<template>
  <component :is="icons[name]" class="icon" aria-hidden="true" />
</template>

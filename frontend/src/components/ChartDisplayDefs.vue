<template>
  <!-- Display-only. The PNG used by the reader, geometry and exports stay untouched. -->
  <svg class="chart-display-defs" aria-hidden="true" focusable="false" width="0" height="0">
    <defs>
      <filter id="chart-ink-clarity" x="0" y="0" width="100%" height="100%" color-interpolation-filters="sRGB">
        <feGaussianBlur in="SourceGraphic" stdDeviation=".7" edgeMode="duplicate" result="soft" />
        <feComposite in="SourceGraphic" in2="soft" operator="arithmetic" k2="1.42" k3="-.42" result="sharp" />
        <!-- Darken midtones gently with neutral ink. White paper and black ink remain unchanged. -->
        <feColorMatrix in="SourceGraphic" type="matrix" values="0 0 0 0 0   0 0 0 0 0   0 0 0 0 0   .2126 .7152 .0722 0 0" />
        <feComponentTransfer><feFuncA type="table" tableValues="0 .05 .11 .17 .20 .20 .17 .12 0" /></feComponentTransfer>
        <feComposite in2="SourceAlpha" operator="in" />
        <feComposite in2="sharp" operator="over" />
      </filter>
    </defs>
  </svg>
</template>
<style>
.chart-display-defs { position: absolute; pointer-events: none; overflow: hidden; }
.chart-ink-preview { filter: url(#chart-ink-clarity); }
</style>

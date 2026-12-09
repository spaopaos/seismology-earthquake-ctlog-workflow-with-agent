// PALM MESS. TRIGGER and MIN_STA are compiled from the active configuration.
// The host checks the 50 Hz, 500-sample template and fixed peak windows.
#define ALL 0xffffffffu
using Index = long long;

// Reuse one spectrum per station/component across templates for the entire day.
extern "C" __global__ void mulspec(const float2** src, const float2* kernel,
                                  float2* out, int bins, int blocks, int ch) {
    int r = blockIdx.y, i = blockIdx.x * 256 + threadIdx.x;
    if (i >= bins * blocks) return;
    float2 x = src[r * 3 + ch][i], y = kernel[r * bins + i % bins];
    // X times conjugate(T) places lag zero at the start of each inverse FFT.
    out[(Index)r * bins * blocks + i] =
        make_float2(x.x*y.x + x.y*y.y, x.y*y.x - x.x*y.y);
}

extern "C" __global__ void normadd(float* out, const float* raw,
        const float** norms, const float* tn, int n, int ch, int* flag, int padded) {
    int r = blockIdx.y, i = blockIdx.x * 256 + threadIdx.x;
    bool trigger = false;
    if (i < n) {
        Index k = (Index)r * n + i;
        // Overlap-save discards the last 499 samples of each 2048-point block.
        Index src = padded ? (Index)r * padded + (i/1549)*2048 + i%1549 : k;
        float value = (raw[src] / norms[3*r+ch][i]) / tn[3*r+ch];
        float sum = ch ? out[k] + value : value;
        if (ch == 2) {
            sum *= 1.f/3.f;
            if (!isfinite(sum)) sum = 0;
            trigger = sum > float(TRIGGER);
        }
        out[k] = sum;
    }
    if (ch == 2) {
        int any = __syncthreads_or(trigger);
        if (!threadIdx.x) flag[r * gridDim.x + blockIdx.x] = any;
    }
}

// One warp scans a trace in time order, skipping groups of 256 samples
// with no crossings. Preserve the first crossing even when a later one is higher.
template<class T> __device__ int nextidx(const T* a, const int* flags,
                                          int n, int pos, T limit) {
    int lane = threadIdx.x, nb = (n+255)/256;
    for (int b = pos/256; b < nb;) {
        unsigned mask = __ballot_sync(ALL, b+lane < nb && flags[b+lane]);
        if (!mask) {
            b += 32;
            continue;
        }
        b += __ffs(mask)-1;
        for (int j = max(pos,b*256); j < min(n,(b+1)*256); j += 32) {
            int i = j+lane;
            unsigned bits = __ballot_sync(ALL, i<n && i<(b+1)*256 && a[i]>limit);
            if (bits) return j + __ffs(bits)-1;
        }
        ++b;
    }
    return n;
}

template<class T> __device__ T peak(const T* a, int len) {
    T m = -2;
    for (int j = threadIdx.x; j < len; j += 32)
        if (a[j] > m) m = a[j];
    for (int d = 16; d; d /= 2) {
        T v = __shfl_down_sync(ALL, m, d);
        if (v > m) m = v;
    }
    return __shfl_sync(ALL, m, 0);
}

extern "C" __global__ void expand(float* cc, const int* flag, int n, int* active) {
    int r = blockIdx.x, lane = threadIdx.x;
    float* a = cc + (Index)r*n;
    const int* f = flag + r*((n+255)/256);
    int t = nextidx(a, f, n, 0, float(TRIGGER));
    if (!lane) active[r] = t < n;
    while (t < n) {
        int len = min(100,n-t);
        float v = peak(a+t,len);
        int j = lane;
        while (j < len && a[t+j] != v) j += 32;
        for (int d = 16; d; d /= 2) j = min(j,__shfl_down_sync(ALL,j,d));
        int k = t + __shfl_sync(ALL,j,0);
        for (int i = max(0,k-25)+lane; i < min(n,k+25); i += 32) a[i] = v;
        __syncwarp();
        // Expansion never reaches the next search window, so flags stay valid.
        t = nextidx(a, f, n, t+300, float(TRIGGER));
    }
}

extern "C" __global__ void stackcc(const float* cc, const int* active,
        const int* offset, const int* starts, int n, int m, double* out, int* flags) {
    int e = blockIdx.y, i = blockIdx.x*256 + threadIdx.x;
    double sum = 0;
    int count = 0;
    if (i < m) {
        // PALM averages over all active stations, including zero-padded edges.
        for (int r = starts[e]; r < starts[e+1]; ++r) {
            if (!active[r]) continue;
            int j = i-offset[r];
            if ((unsigned)j < (unsigned)n) sum += cc[(Index)r*n+j];
            ++count;
        }
        sum = count >= MIN_STA ? sum/count : 0;
        out[(Index)e*m+i] = sum;
    }
    int any = __syncthreads_or(sum > TRIGGER);
    if (!threadIdx.x) flags[e*gridDim.x+blockIdx.x] = any;
}

extern "C" __global__ void detect(const double* stack, const int* flag,
                                  int m, int cap, double* out, int* counts) {
    int e = blockIdx.x, lane = threadIdx.x, k = 0;
    const double* a = stack + (Index)e*m;
    const int* f = flag + e*((m+255)/256);
    for (int t = nextidx(a,f,m,0,double(TRIGGER)); t < m;
         t = nextidx(a,f,m,t+300,double(TRIGGER))) {
        int len = min(100,m-t);
        double v = peak(a+t,len);
        if (!lane) {
            // Use the median of all tied indices, including half-sample times.
            int ties[100], nt = 0;
            for (int j = 0; j < len; ++j)
                if (a[t+j] == v) ties[nt++] = j;
            out[((Index)e*cap+k)*2] = (t + .5*(ties[(nt-1)/2]+ties[nt/2])) / 50.;
            out[((Index)e*cap+k)*2+1] = v;
        }
        ++k;
    }
    if (!lane) counts[e] = k;
}

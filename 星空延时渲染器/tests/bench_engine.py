import sys, time
sys.path.insert(0, r"F:\XKHS1\星空延时渲染器")
import engine
for w,h,limit in ((1920,1080,8),(3840,2160,8)):
    s=engine.RenderSettings(folder=r"F:\XKHS1", start=400, end=400+limit-1, width=w, height=h,
        aspect="16:9", fps=30, trail_mode="direct", trail_gain=1.6, trail_floor=4,
        cloud_remove=0.6, lp_remove=0.2, hold_frames=0, sky_samples=4)
    r=engine.Renderer(s); r.build()
    t=time.time(); n=0
    for f in r.frames(): n+=1
    dt=time.time()-t
    print("%dx%d: %d frames in %.1fs -> %.2f s/frame, ETA 600 frames = %.1f min" % (w,h,n,dt,dt/n,dt/n*600/60), flush=True)

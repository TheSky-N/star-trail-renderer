import glob, os
from PIL import Image
files=sorted(glob.glob(r"F:\XKHS1\*.jpg"))
out=r"F:\XKHS1\星空延时渲染器\tests\sample"
idx=list(range(0,600,15))[:40]
for k,i in enumerate(idx):
    im=Image.open(files[i]); im.draft('RGB',(960,640)); im=im.convert('RGB')
    im.thumbnail((960,640), Image.LANCZOS)
    im.save(os.path.join(out, os.path.basename(files[i])), quality=90)
print("sample frames:", len(idx))

// Minimal window-only Windows Graphics Capture helper.
// One request -> one high-quality JPEG on stdout. No desktop capture, files or network.
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>
#include <wincodec.h>
#include <objidl.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>
#include <winrt/Windows.Foundation.Metadata.h>
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <fcntl.h>
#include <io.h>
#include <stdexcept>
#include <vector>

using namespace winrt;
using namespace winrt::Windows::Graphics::Capture;
using namespace winrt::Windows::Graphics::DirectX;
using namespace winrt::Windows::Graphics::DirectX::Direct3D11;
using winrt::Windows::Foundation::Metadata::ApiInformation;
using namespace std::chrono_literals;

static void packet(const void* data, uint32_t size) {
    if (fwrite(&size, sizeof(size), 1, stdout) != 1) throw std::runtime_error("pipe closed");
    if (size && fwrite(data, 1, size, stdout) != size) throw std::runtime_error("pipe closed");
    if (fflush(stdout)) throw std::runtime_error("pipe closed");
}

static void validate(HWND hwnd, DWORD expected) {
    DWORD pid = 0;
    if (!IsWindow(hwnd) || GetAncestor(hwnd, GA_ROOT) != hwnd ||
        !GetWindowThreadProcessId(hwnd, &pid) || pid != expected)
        throw std::runtime_error("target window changed or closed");
}

class WindowCapture {
    HWND hwnd_;
    DWORD pid_;
    UINT outW_, outH_;
    com_ptr<ID3D11Device> device_;
    com_ptr<ID3D11DeviceContext> context_;
    com_ptr<IWICImagingFactory> wic_;
    com_ptr<ID3D11Texture2D> staging_;
    IDirect3DDevice runtimeDevice_{nullptr};
    GraphicsCaptureItem item_{nullptr};
    Direct3D11CaptureFramePool pool_{nullptr};
    GraphicsCaptureSession session_{nullptr};
    winrt::Windows::Graphics::SizeInt32 poolSize_{};
public:
    WindowCapture(HWND hwnd, DWORD pid, UINT w, UINT h) : hwnd_(hwnd), pid_(pid), outW_(w), outH_(h) {
        validate(hwnd_,pid_);
        if (!GraphicsCaptureSession::IsSupported()) throw std::runtime_error("Windows Graphics Capture unavailable");
        // Hardware device only. Never fall back silently to CPU/WARP.
        D3D_FEATURE_LEVEL level{};
        check_hresult(D3D11CreateDevice(nullptr,D3D_DRIVER_TYPE_HARDWARE,nullptr,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,nullptr,0,D3D11_SDK_VERSION,
            device_.put(), &level, context_.put()));
        auto dxgi=device_.as<IDXGIDevice>();
        com_ptr<::IInspectable> inspectable;
        check_hresult(CreateDirect3D11DeviceFromDXGIDevice(dxgi.get(),inspectable.put()));
        runtimeDevice_=inspectable.as<IDirect3DDevice>();
        auto interop=get_activation_factory<GraphicsCaptureItem,IGraphicsCaptureItemInterop>();
        check_hresult(interop->CreateForWindow(hwnd_,guid_of<GraphicsCaptureItem>(),put_abi(item_)));
        poolSize_=item_.Size();
        check_size(poolSize_.Width,poolSize_.Height);
        pool_=Direct3D11CaptureFramePool::CreateFreeThreaded(runtimeDevice_,
            DirectXPixelFormat::B8G8R8A8UIntNormalized,2,poolSize_);
        session_=pool_.CreateCaptureSession(item_);
        if(ApiInformation::IsPropertyPresent(L"Windows.Graphics.Capture.GraphicsCaptureSession",L"IsCursorCaptureEnabled"))
            session_.IsCursorCaptureEnabled(true);
        // Keep the OS capture indicator. Set a compositor-side interval when available.
        if(ApiInformation::IsPropertyPresent(L"Windows.Graphics.Capture.GraphicsCaptureSession",L"MinUpdateInterval"))
            session_.MinUpdateInterval(250ms);
        wic_=create_instance<IWICImagingFactory>(CLSID_WICImagingFactory);
        session_.StartCapture();
    }
    ~WindowCapture() {
        try { if(session_) session_.Close(); } catch(...) {}
        try { if(pool_) pool_.Close(); } catch(...) {}
    }
    static void check_size(UINT w,UINT h) {
        if(w<2 || h<2 || static_cast<uint64_t>(w)*h>8500000ull)
            throw std::runtime_error("window size exceeds safe capture limit");
    }
    Direct3D11CaptureFrame latest() {
        validate(hwnd_,pid_);
        if(IsIconic(hwnd_) || !IsWindowVisible(hwnd_)) return nullptr;
        // Drain the tiny frame pool, keep the most recent available frame,
        // and briefly allow the compositor to deliver a fresher one.
        Direct3D11CaptureFrame pending{nullptr};
        for(int i=0;i<4;i++){
            auto f=pool_.TryGetNextFrame();
            if(!f)break;
            if(pending)pending.Close();
            pending=f;
        }
        auto end=std::chrono::steady_clock::now()+(pending?150ms:1800ms);
        while(std::chrono::steady_clock::now()<end) {
            auto f=pool_.TryGetNextFrame();
            if(f){
                if(pending)pending.Close();
                pending=f;
                break;
            }
            Sleep(15);
        }
        if(!pending)return nullptr;
        auto sz=pending.ContentSize();
        check_size(sz.Width,sz.Height);
        if(sz.Width!=poolSize_.Width || sz.Height!=poolSize_.Height){
            pending.Close();
            poolSize_=sz;
            pool_.Recreate(runtimeDevice_,DirectXPixelFormat::B8G8R8A8UIntNormalized,2,poolSize_);
            return nullptr;
        }
        return pending;
    }
    void capture() {
        auto frame=latest();
        if(!frame){packet(nullptr,0);return;}
        auto dims=frame.ContentSize();
        auto access=frame.Surface().as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>();
        com_ptr<ID3D11Texture2D> texture;
        check_hresult(access->GetInterface(__uuidof(ID3D11Texture2D),texture.put_void()));
        D3D11_TEXTURE2D_DESC desc{};
        texture->GetDesc(&desc);
        if(!staging_) {
            desc.Usage=D3D11_USAGE_STAGING;desc.BindFlags=0;desc.CPUAccessFlags=D3D11_CPU_ACCESS_READ;desc.MiscFlags=0;
            check_hresult(device_->CreateTexture2D(&desc,nullptr,staging_.put()));
        } else {
            D3D11_TEXTURE2D_DESC old{};staging_->GetDesc(&old);
            if(old.Width!=desc.Width || old.Height!=desc.Height) {
                staging_=nullptr;desc.Usage=D3D11_USAGE_STAGING;desc.BindFlags=0;
                desc.CPUAccessFlags=D3D11_CPU_ACCESS_READ;desc.MiscFlags=0;
                check_hresult(device_->CreateTexture2D(&desc,nullptr,staging_.put()));
            }
        }
        context_->CopyResource(staging_.get(),texture.get());
        frame.Close(); // release capture buffer before CPU compression
        D3D11_MAPPED_SUBRESOURCE mapped{};
        check_hresult(context_->Map(staging_.get(),0,D3D11_MAP_READ,0,&mapped));
        com_ptr<IWICBitmap> bitmap;
        HRESULT hr=wic_->CreateBitmapFromMemory(dims.Width,dims.Height,GUID_WICPixelFormat32bppBGR,
            mapped.RowPitch,mapped.RowPitch*dims.Height,static_cast<BYTE*>(mapped.pData),bitmap.put());
        context_->Unmap(staging_.get(),0);
        check_hresult(hr);
        // Scale without upscaling. Center on a fixed, even output frame.
        double scale=std::min({1.0,double(outW_)/dims.Width,double(outH_)/dims.Height});
        UINT sw=std::max(1u,UINT(dims.Width*scale)), sh=std::max(1u,UINT(dims.Height*scale));
        com_ptr<IWICBitmapScaler> scaler;
        check_hresult(wic_->CreateBitmapScaler(scaler.put()));
        check_hresult(scaler->Initialize(bitmap.get(),sw,sh,WICBitmapInterpolationModeFant));
        com_ptr<IWICFormatConverter> convert;
        check_hresult(wic_->CreateFormatConverter(convert.put()));
        check_hresult(convert->Initialize(scaler.get(),GUID_WICPixelFormat24bppBGR,WICBitmapDitherTypeNone,nullptr,0,WICBitmapPaletteTypeCustom));
        UINT stride=outW_*3;
        std::vector<BYTE> pixels(size_t(stride)*outH_,32);
        UINT left=(outW_-sw)/2,top=(outH_-sh)/2;
        WICRect rect{0,0,(INT)sw,(INT)sh};
        BYTE* dest=pixels.data()+size_t(top)*stride+left*3;
        UINT remaining=static_cast<UINT>(pixels.data()+pixels.size()-dest);
        check_hresult(convert->CopyPixels(&rect,stride,remaining,dest));
        com_ptr<IStream> stream;
        check_hresult(CreateStreamOnHGlobal(nullptr,TRUE,stream.put()));
        com_ptr<IWICBitmapEncoder> encoder;
        check_hresult(wic_->CreateEncoder(GUID_ContainerFormatJpeg,nullptr,encoder.put()));
        check_hresult(encoder->Initialize(stream.get(),WICBitmapEncoderNoCache));
        com_ptr<IWICBitmapFrameEncode> output;
        com_ptr<IPropertyBag2> properties;
        check_hresult(encoder->CreateNewFrame(output.put(),properties.put()));
        PROPBAG2 option{};VARIANT value{};option.pstrName=const_cast<LPOLESTR>(L"ImageQuality");
        value.vt=VT_R4;value.fltVal=0.94f;properties->Write(1,&option,&value);
        option.pstrName=const_cast<LPOLESTR>(L"JpegYCrCbSubsampling");
        value.vt=VT_UI1;value.bVal=WICJpegYCrCbSubsampling444;properties->Write(1,&option,&value);
        check_hresult(output->Initialize(properties.get()));
        check_hresult(output->SetSize(outW_,outH_));
        WICPixelFormatGUID fmt=GUID_WICPixelFormat24bppBGR;
        check_hresult(output->SetPixelFormat(&fmt));
        if(fmt!=GUID_WICPixelFormat24bppBGR)throw std::runtime_error("JPEG BGR unsupported");
        check_hresult(output->WritePixels(outH_,stride,static_cast<UINT>(pixels.size()),pixels.data()));
        check_hresult(output->Commit());check_hresult(encoder->Commit());
        STATSTG stat{};check_hresult(stream->Stat(&stat,STATFLAG_NONAME));
        if(stat.cbSize.QuadPart>16*1024*1024 || stat.cbSize.QuadPart<1)throw std::runtime_error("JPEG size limit");
        HGLOBAL global{};check_hresult(GetHGlobalFromStream(stream.get(),&global));
        void* bytes=GlobalLock(global);if(!bytes)throw std::runtime_error("JPEG stream lock failed");
        try {packet(bytes,static_cast<uint32_t>(stat.cbSize.QuadPart));}
        catch(...) {GlobalUnlock(global);throw;}
        GlobalUnlock(global);
    }
};

int wmain(int argc,wchar_t**argv) {
    _setmode(_fileno(stdout),_O_BINARY);
    _setmode(_fileno(stdin),_O_BINARY);
    try {
        if(argc!=5)throw std::runtime_error("usage: KBWindowCapture HWND PID width height");
        auto hwnd=reinterpret_cast<HWND>(std::stoull(argv[1]));
        DWORD pid=std::stoul(argv[2]);UINT width=std::stoul(argv[3]),height=std::stoul(argv[4]);
        if(width<2||height<2||width>2560||height>2560||width%2||height%2)throw std::runtime_error("invalid dimensions");
        init_apartment(apartment_type::multi_threaded);
        SetPriorityClass(GetCurrentProcess(),BELOW_NORMAL_PRIORITY_CLASS);
        WindowCapture capture(hwnd,pid,width,height);
        // Ready handshake, distinct from zero-size empty frame.
        const char hello[]="KBC1";packet(hello,4);
        for(int command;(command=getchar())!=EOF;) {
            if(command=='Q')break;
            if(command!='C')throw std::runtime_error("invalid command");
            capture.capture();
        }
        return 0;
    } catch(hresult_error const& e) {fwprintf(stderr,L"Windows Graphics Capture: 0x%08X %ls\n",unsigned(e.code().value),e.message().c_str());}
      catch(std::exception const& e){fprintf(stderr,"Capture: %s\n",e.what());}
    return 2;
}

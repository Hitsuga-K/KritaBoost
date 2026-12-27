// Continuous WGC window capture -> D3D11 video processor -> hardware H.264 MP4.
// This process accepts only a single top-level HWND belonging to the supplied PID.
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <d3d11.h>
#include <d3d10.h>
#include <dxgi.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfreadwrite.h>
#include <mferror.h>
#include <codecapi.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Foundation.Metadata.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>
#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdint>
#include <filesystem>
#include <stdexcept>
#include <string>

using namespace winrt;
using namespace winrt::Windows::Graphics::Capture;
using namespace winrt::Windows::Graphics::DirectX;
using namespace winrt::Windows::Graphics::DirectX::Direct3D11;
using winrt::Windows::Foundation::Metadata::ApiInformation;
using Clock=std::chrono::steady_clock;
using namespace std::chrono_literals;

static void output(const char* type,uint64_t a=0,uint64_t b=0,uint64_t c=0,uint64_t d=0){
    printf("%s %llu %llu %llu %llu\n",type,(unsigned long long)a,(unsigned long long)b,(unsigned long long)c,(unsigned long long)d);
    fflush(stdout);
}
static void validate(HWND hwnd,DWORD expected){
    DWORD pid=0;
    if(!IsWindow(hwnd)||GetAncestor(hwnd,GA_ROOT)!=hwnd||
       !GetWindowThreadProcessId(hwnd,&pid)||pid!=expected)
        throw std::runtime_error("target window changed or closed");
}
static UINT count_hardware(){
    MFT_REGISTER_TYPE_INFO in{MFMediaType_Video,MFVideoFormat_NV12};
    MFT_REGISTER_TYPE_INFO out{MFMediaType_Video,MFVideoFormat_H264};
    IMFActivate** encoders=nullptr;UINT count=0;
    check_hresult(MFTEnumEx(MFT_CATEGORY_VIDEO_ENCODER,
        MFT_ENUM_FLAG_HARDWARE|MFT_ENUM_FLAG_SORTANDFILTER,&in,&out,&encoders,&count));
    for(UINT i=0;i<count;i++)encoders[i]->Release();
    CoTaskMemFree(encoders);
    return count;
}
static void media_type(IMFMediaType* t,GUID subtype,UINT w,UINT h,UINT fps){
    check_hresult(t->SetGUID(MF_MT_MAJOR_TYPE,MFMediaType_Video));
    check_hresult(t->SetGUID(MF_MT_SUBTYPE,subtype));
    check_hresult(t->SetUINT32(MF_MT_INTERLACE_MODE,MFVideoInterlace_Progressive));
    check_hresult(MFSetAttributeSize(t,MF_MT_FRAME_SIZE,w,h));
    check_hresult(MFSetAttributeRatio(t,MF_MT_FRAME_RATE,fps,1));
    check_hresult(MFSetAttributeRatio(t,MF_MT_PIXEL_ASPECT_RATIO,1,1));
    check_hresult(t->SetUINT32(MF_MT_VIDEO_NOMINAL_RANGE,MFNominalRange_16_235));
    check_hresult(t->SetUINT32(MF_MT_YUV_MATRIX,MFVideoTransferMatrix_BT709));
    check_hresult(t->SetUINT32(MF_MT_VIDEO_PRIMARIES,MFVideoPrimaries_BT709));
    check_hresult(t->SetUINT32(MF_MT_TRANSFER_FUNCTION,MFVideoTransFunc_709));
}

class Recorder{
    HWND hwnd_;DWORD pid_;UINT w_,h_,fps_,bitrate_;std::wstring path_;
    com_ptr<ID3D11Device> device_;
    com_ptr<ID3D11DeviceContext> context_;
    com_ptr<ID3D11VideoDevice> videoDevice_;
    com_ptr<ID3D11VideoContext> videoContext_;
    com_ptr<ID3D11VideoProcessorEnumerator> processorEnum_;
    com_ptr<ID3D11VideoProcessor> processor_;
    UINT procW_=0,procH_=0;
    com_ptr<ID3D11Texture2D> currentNV12_;
    IDirect3DDevice runtimeDevice_{nullptr};
    GraphicsCaptureItem item_{nullptr};
    Direct3D11CaptureFramePool pool_{nullptr};
    GraphicsCaptureSession capture_{nullptr};
    winrt::Windows::Graphics::SizeInt32 poolSize_{};
    com_ptr<IMFDXGIDeviceManager> dxgiManager_;
    com_ptr<IMFSinkWriter> writer_;
    DWORD stream_=0;
    bool finalized_=false;
public:
    uint64_t frames=0,fresh=0,missed=0,lastPts=0;
    Recorder(HWND hwnd,DWORD pid,UINT w,UINT h,UINT fps,UINT bitrate,std::wstring outputPath)
        :hwnd_(hwnd),pid_(pid),w_(w),h_(h),fps_(fps),bitrate_(bitrate),path_(std::move(outputPath)){
        validate(hwnd_,pid_);
        if(GetFileAttributesW(path_.c_str())!=INVALID_FILE_ATTRIBUTES)
            throw std::runtime_error("refusing to overwrite an existing video");
        if(!GraphicsCaptureSession::IsSupported())throw std::runtime_error("WGC not available");
        if(!count_hardware())throw std::runtime_error("No hardware H264 encoder registered with Media Foundation");
        D3D_FEATURE_LEVEL level{};
        check_hresult(D3D11CreateDevice(nullptr,D3D_DRIVER_TYPE_HARDWARE,nullptr,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT|D3D11_CREATE_DEVICE_VIDEO_SUPPORT,
            nullptr,0,D3D11_SDK_VERSION,device_.put(),&level,context_.put()));
        if(auto multi=context_.try_as<ID3D10Multithread>())multi->SetMultithreadProtected(TRUE);
        videoDevice_=device_.as<ID3D11VideoDevice>();
        videoContext_=context_.as<ID3D11VideoContext>();
        auto dxgi=device_.as<IDXGIDevice>();
        com_ptr<::IInspectable> inspectable;
        check_hresult(CreateDirect3D11DeviceFromDXGIDevice(dxgi.get(),inspectable.put()));
        runtimeDevice_=inspectable.as<IDirect3DDevice>();
        auto interop=get_activation_factory<GraphicsCaptureItem,IGraphicsCaptureItemInterop>();
        check_hresult(interop->CreateForWindow(hwnd_,guid_of<GraphicsCaptureItem>(),put_abi(item_)));
        poolSize_=item_.Size();check_size(poolSize_.Width,poolSize_.Height);
        pool_=Direct3D11CaptureFramePool::CreateFreeThreaded(runtimeDevice_,
            DirectXPixelFormat::B8G8R8A8UIntNormalized,2,poolSize_);
        capture_=pool_.CreateCaptureSession(item_);
        if(ApiInformation::IsPropertyPresent(L"Windows.Graphics.Capture.GraphicsCaptureSession",L"IsCursorCaptureEnabled"))
            capture_.IsCursorCaptureEnabled(true);
        // No slow snapshot interval: actual video cadence.
        if(ApiInformation::IsPropertyPresent(L"Windows.Graphics.Capture.GraphicsCaptureSession",L"MinUpdateInterval"))
            capture_.MinUpdateInterval(std::chrono::microseconds(1000000/fps_));
        UINT token;check_hresult(MFCreateDXGIDeviceManager(&token,dxgiManager_.put()));
        check_hresult(dxgiManager_->ResetDevice(device_.get(),token));
        com_ptr<IMFAttributes> attrs;check_hresult(MFCreateAttributes(attrs.put(),5));
        check_hresult(attrs->SetUINT32(MF_READWRITE_ENABLE_HARDWARE_TRANSFORMS,TRUE));
        check_hresult(attrs->SetUINT32(MF_READWRITE_D3D_OPTIONAL,FALSE));
        check_hresult(attrs->SetUnknown(MF_SINK_WRITER_D3D_MANAGER,dxgiManager_.get()));
        // Limit queued samples explicitly rather than blocking on Writer throttling.
        check_hresult(attrs->SetUINT32(MF_SINK_WRITER_DISABLE_THROTTLING,TRUE));
        check_hresult(MFCreateSinkWriterFromURL(path_.c_str(),nullptr,attrs.get(),writer_.put()));
        com_ptr<IMFMediaType> out;check_hresult(MFCreateMediaType(out.put()));
        media_type(out.get(),MFVideoFormat_H264,w_,h_,fps_);
        check_hresult(out->SetUINT32(MF_MT_AVG_BITRATE,bitrate_));
        check_hresult(out->SetUINT32(MF_MT_MPEG2_PROFILE,eAVEncH264VProfile_High));
        check_hresult(writer_->AddStream(out.get(),&stream_));
        com_ptr<IMFMediaType> in;check_hresult(MFCreateMediaType(in.put()));
        media_type(in.get(),MFVideoFormat_NV12,w_,h_,fps_);
        check_hresult(writer_->SetInputMediaType(stream_,in.get(),nullptr));
        check_hresult(writer_->BeginWriting());
        // Windows 10 lacks the hardware-only Sink Writer attribute. Check
        // the actual encoder transform, not just the capability list.
        auto extended=writer_.as<IMFSinkWriterEx>();
        bool verified=false;
        for(DWORD i=0;i<8;i++){
            GUID category{};com_ptr<IMFTransform> transform;
            if(FAILED(extended->GetTransformForStream(stream_,i,&category,transform.put())))break;
            if(category==MFT_CATEGORY_VIDEO_ENCODER){
                com_ptr<IMFAttributes> actual;
                if(SUCCEEDED(transform->GetAttributes(actual.put()))){
                    MF_ATTRIBUTE_TYPE type{};
                    if(SUCCEEDED(actual->GetItemType(MFT_ENUM_HARDWARE_URL_Attribute,&type)))verified=true;
                }
            }
        }
        if(!verified)throw std::runtime_error("Sink Writer did not select a verified hardware H264 encoder");
        capture_.StartCapture();
    }
    ~Recorder(){
        try{if(capture_)capture_.Close();}catch(...){}
        try{if(pool_)pool_.Close();}catch(...){}
        try{if(writer_&&!finalized_)writer_->Finalize();}catch(...){}
    }
    static void check_size(UINT w,UINT h){
        if(w<2||h<2||uint64_t(w)*h>8500000ull)throw std::runtime_error("window too large");
    }
    bool visible(){
        validate(hwnd_,pid_);
        return IsWindowVisible(hwnd_)&&!IsIconic(hwnd_);
    }
    bool enough_disk(uint64_t budget){
        ULARGE_INTEGER available{};
        auto parent=std::filesystem::path(path_).parent_path().wstring();
        if(!GetDiskFreeSpaceExW(parent.c_str(),&available,nullptr,nullptr)||available.QuadPart<2ull*1024*1024*1024)
            return false;
        WIN32_FILE_ATTRIBUTE_DATA data{};
        if(GetFileAttributesExW(path_.c_str(),GetFileExInfoStandard,&data)){
            uint64_t size=(uint64_t(data.nFileSizeHigh)<<32)|data.nFileSizeLow;
            if(size>=budget)return false;
        }
        // Budget is also guarded against delayed file writes using the bitrate.
        return frames*uint64_t(bitrate_)/fps_/8<budget;
    }
    void reset_processor(UINT iw,UINT ih){
        if(iw==procW_&&ih==procH_&&processor_)return;
        D3D11_VIDEO_PROCESSOR_CONTENT_DESC desc{};
        desc.InputFrameFormat=D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE;
        desc.InputFrameRate={fps_,1};desc.InputWidth=iw;desc.InputHeight=ih;
        desc.OutputFrameRate={fps_,1};desc.OutputWidth=w_;desc.OutputHeight=h_;
        desc.Usage=D3D11_VIDEO_USAGE_PLAYBACK_NORMAL;
        processor_=nullptr;processorEnum_=nullptr;
        check_hresult(videoDevice_->CreateVideoProcessorEnumerator(&desc,processorEnum_.put()));
        check_hresult(videoDevice_->CreateVideoProcessor(processorEnum_.get(),0,processor_.put()));
        videoContext_->VideoProcessorSetStreamFrameFormat(processor_.get(),0,D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE);
        D3D11_VIDEO_PROCESSOR_COLOR_SPACE input{};input.RGB_Range=0;
        D3D11_VIDEO_PROCESSOR_COLOR_SPACE outputSpace{};outputSpace.RGB_Range=1;outputSpace.YCbCr_Matrix=1;
        videoContext_->VideoProcessorSetStreamColorSpace(processor_.get(),0,&input);
        videoContext_->VideoProcessorSetOutputColorSpace(processor_.get(),&outputSpace);
        procW_=iw;procH_=ih;
    }
    // Drain the at-most-two compositor buffers. Convert only on new frames.
    bool update_texture(){
        Direct3D11CaptureFrame latest{nullptr};
        for(int i=0;i<4;i++){auto next=pool_.TryGetNextFrame();if(!next)break;if(latest)latest.Close();latest=next;}
        if(!latest)return false;
        auto dims=latest.ContentSize();check_size(dims.Width,dims.Height);
        if(dims.Width!=poolSize_.Width||dims.Height!=poolSize_.Height){
            latest.Close();poolSize_=dims;pool_.Recreate(runtimeDevice_,DirectXPixelFormat::B8G8R8A8UIntNormalized,2,poolSize_);
            return false;
        }
        auto access=latest.Surface().as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>();
        com_ptr<ID3D11Texture2D> texture;
        check_hresult(access->GetInterface(__uuidof(ID3D11Texture2D),texture.put_void()));
        D3D11_TEXTURE2D_DESC source{};texture->GetDesc(&source);
        reset_processor(source.Width,source.Height);
        D3D11_TEXTURE2D_DESC outputDesc{};
        outputDesc.Width=w_;outputDesc.Height=h_;outputDesc.MipLevels=1;outputDesc.ArraySize=1;
        outputDesc.Format=DXGI_FORMAT_NV12;outputDesc.SampleDesc.Count=1;
        outputDesc.Usage=D3D11_USAGE_DEFAULT;outputDesc.BindFlags=D3D11_BIND_RENDER_TARGET;
        com_ptr<ID3D11Texture2D> converted;
        check_hresult(device_->CreateTexture2D(&outputDesc,nullptr,converted.put()));
        D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC iv{};iv.ViewDimension=D3D11_VPIV_DIMENSION_TEXTURE2D;
        D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC ov{};ov.ViewDimension=D3D11_VPOV_DIMENSION_TEXTURE2D;
        com_ptr<ID3D11VideoProcessorInputView> input;
        com_ptr<ID3D11VideoProcessorOutputView> outputView;
        check_hresult(videoDevice_->CreateVideoProcessorInputView(texture.get(),processorEnum_.get(),&iv,input.put()));
        check_hresult(videoDevice_->CreateVideoProcessorOutputView(converted.get(),processorEnum_.get(),&ov,outputView.put()));
        double ratio=std::min(double(w_)/dims.Width,double(h_)/dims.Height);
        LONG dw=std::max(2L,LONG(dims.Width*ratio)/2*2),dh=std::max(2L,LONG(dims.Height*ratio)/2*2);
        LONG left=(LONG(w_)-dw)/2,top=(LONG(h_)-dh)/2;
        left=left/2*2;top=top/2*2;
        RECT src{0,0,dims.Width,dims.Height},dst{left,top,left+dw,top+dh},target{0,0,(LONG)w_,(LONG)h_};
        videoContext_->VideoProcessorSetStreamSourceRect(processor_.get(),0,TRUE,&src);
        videoContext_->VideoProcessorSetStreamDestRect(processor_.get(),0,TRUE,&dst);
        videoContext_->VideoProcessorSetOutputTargetRect(processor_.get(),TRUE,&target);
        D3D11_VIDEO_COLOR bg{};bg.YCbCr.Y=16.f/255.f;bg.YCbCr.Cb=.5f;bg.YCbCr.Cr=.5f;bg.YCbCr.A=1.f;
        videoContext_->VideoProcessorSetOutputBackgroundColor(processor_.get(),TRUE,&bg);
        D3D11_VIDEO_PROCESSOR_STREAM stream{};stream.Enable=TRUE;stream.pInputSurface=input.get();
        check_hresult(videoContext_->VideoProcessorBlt(processor_.get(),outputView.get(),0,1,&stream));
        latest.Close();
        currentNV12_=std::move(converted);
        fresh++;
        return true;
    }
    bool can_accept(){
        if(!frames)return true;
        MF_SINK_WRITER_STATISTICS stats{};stats.cb=sizeof(stats);
        check_hresult(writer_->GetStatistics(stream_,&stats));
        return stats.qwNumSamplesReceived<=stats.qwNumSamplesEncoded+12 &&
               stats.qwNumSamplesReceived<=stats.qwNumSamplesProcessed+16 &&
               stats.dwByteCountQueued<32*1024*1024;
    }
    bool sample(uint64_t pts,uint64_t duration){
        update_texture();
        if(!currentNV12_)return false;
        com_ptr<IMFMediaBuffer> buffer;
        check_hresult(MFCreateDXGISurfaceBuffer(__uuidof(ID3D11Texture2D),currentNV12_.get(),0,FALSE,buffer.put()));
        if(auto two=buffer.try_as<IMF2DBuffer>()){DWORD length=0;if(SUCCEEDED(two->GetContiguousLength(&length)))buffer->SetCurrentLength(length);}
        com_ptr<IMFSample> sample;check_hresult(MFCreateSample(sample.put()));
        check_hresult(sample->AddBuffer(buffer.get()));
        check_hresult(sample->SetSampleTime(pts));
        check_hresult(sample->SetSampleDuration(duration));
        check_hresult(writer_->WriteSample(stream_,sample.get()));
        lastPts=pts;frames++;return true;
    }
    void finalize(){
        if(finalized_)return;
        // Finalize MP4 even when user paused or limit reached.
        capture_.Close();capture_=nullptr;pool_.Close();pool_=nullptr;
        check_hresult(writer_->Finalize());
        finalized_=true;
    }
};

int wmain(int argc,wchar_t**argv){
    try{
        init_apartment(apartment_type::multi_threaded);
        check_hresult(MFStartup(MF_VERSION));
        if(argc==2&&std::wstring(argv[1])==L"--probe"){
            output("HARDWARE",count_hardware());MFShutdown();return 0;
        }
        if(argc!=9)throw std::runtime_error("usage: HWND PID width height fps bitrate budget output");
        HWND hwnd=reinterpret_cast<HWND>(std::stoull(argv[1]));
        DWORD pid=std::stoul(argv[2]);UINT w=std::stoul(argv[3]),h=std::stoul(argv[4]),fps=std::stoul(argv[5]),br=std::stoul(argv[6]);
        uint64_t budget=std::stoull(argv[7]);
        if(w<2||h<2||w>2560||h>2560||w%2||h%2||fps!=30||br<1000000||br>40000000||budget<1048576)
            throw std::runtime_error("invalid video parameters");
        SetPriorityClass(GetCurrentProcess(),NORMAL_PRIORITY_CLASS);
        {
            Recorder rec(hwnd,pid,w,h,fps,br,argv[8]);
            output("READY",w,h,fps,count_hardware());
            HANDLE input=GetStdHandle(STD_INPUT_HANDLE);
            bool running=true,paused=false;
            uint64_t ticks=0;
            const auto dt=std::chrono::nanoseconds(1000000000ull/fps);
            auto next=Clock::now(),lastReport=next,lastDisk=next;
            winrt::handle paceTimer{CreateWaitableTimerExW(nullptr,nullptr,CREATE_WAITABLE_TIMER_HIGH_RESOLUTION,TIMER_ALL_ACCESS)};
            while(running){
                DWORD available=0;
                if(!PeekNamedPipe(input,nullptr,0,nullptr,&available,nullptr)){running=false;break;}
                while(available--){
                    char c=0;DWORD got=0;
                    if(!ReadFile(input,&c,1,&got,nullptr)||!got){running=false;break;}
                    if(c=='Q'){running=false;break;}
                    if(c=='P')paused=true;
                    if(c=='R'){paused=false;next=Clock::now();}
                }
                if(!running)break;
                auto now=Clock::now();
                if(paused||!rec.visible()){next=now+dt;Sleep(10);continue;}
                if(now>=lastDisk+1s){
                    if(!rec.enough_disk(budget)){output("LIMIT");break;}
                    lastDisk=now;
                }
                if(now<next){
                    if(paceTimer){
                        LARGE_INTEGER due{};
                        due.QuadPart=-std::max<int64_t>(1,std::chrono::duration_cast<std::chrono::nanoseconds>(next-now).count()/100);
                        if(SetWaitableTimer(paceTimer.get(),&due,0,nullptr,nullptr,FALSE)){
                            WaitForSingleObject(paceTimer.get(),50);
                            continue;
                        }
                    }
                    Sleep(1);continue;
                }
                // Leave gaps rather than queue an unlimited backlog if the encoder falls behind.
                auto behind=now-next;
                if(rec.frames&&behind>dt*2){
                    auto skipped=uint64_t(behind/dt);
                    ticks+=skipped;rec.missed+=skipped;next+=dt*skipped;
                }
                uint64_t pts=ticks*10000000ull/fps;
                uint64_t dur=(ticks+1)*10000000ull/fps-pts;
                if(!rec.can_accept()){if(rec.frames){ticks++;rec.missed++;}}
                else if(rec.sample(pts,dur))ticks++;
                next+=dt;
                if(now>=lastReport+1s){
                    output("PROGRESS",rec.frames,rec.fresh,rec.missed,ticks*1000/fps);
                    lastReport=now;
                }
            }
            rec.finalize();
            output("DONE",rec.frames,rec.fresh,rec.missed,ticks*1000/fps);
        }
        MFShutdown();return 0;
    }catch(hresult_error const&e){fwprintf(stderr,L"Video capture 0x%08X %ls\n",unsigned(e.code().value),e.message().c_str());}
     catch(std::exception const&e){fprintf(stderr,"Video capture: %s\n",e.what());}
    return 2;
}

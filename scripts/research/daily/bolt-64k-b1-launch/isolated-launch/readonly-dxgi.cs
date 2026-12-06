using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class ReadOnlyDxgi {
 [StructLayout(LayoutKind.Sequential)] public struct Luid { public uint Low; public int High; }
 [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] public struct Desc {
  [MarshalAs(UnmanagedType.ByValTStr,SizeConst=128)] public string Description;
  public uint Vendor,Device,Subsys,Revision;
  public UIntPtr DedicatedVideo,DedicatedSystem,SharedSystem;
  public Luid Id; public uint Flags;
 }
 [StructLayout(LayoutKind.Sequential)] public struct Info {public ulong Budget,CurrentUsage,AvailableForReservation,CurrentReservation;}
 [DllImport("dxgi.dll")] static extern int CreateDXGIFactory1(ref Guid id,out IntPtr factory);
 [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int EnumDelegate(IntPtr self,uint i,out IntPtr adapter);
 [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int DescDelegate(IntPtr self,out Desc desc);
 [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int QueryDelegate(IntPtr self,uint node,int segment,out Info info);
 static T Method<T>(IntPtr obj,int slot) {return Marshal.GetDelegateForFunctionPointer<T>(Marshal.ReadIntPtr(Marshal.ReadIntPtr(obj),slot*IntPtr.Size));}
 public static object[] Read() {
  Guid fid=new Guid("770aae78-f26f-4dba-a829-253c83d1b387"); IntPtr factory;
  Marshal.ThrowExceptionForHR(CreateDXGIFactory1(ref fid,out factory));
  var rows=new List<object>();
  try {var en=Method<EnumDelegate>(factory,12);
   for(uint i=0;i<16;i++) {IntPtr a; int hr=en(factory,i,out a); if(hr==unchecked((int)0x887A0002))break; Marshal.ThrowExceptionForHR(hr);
    try {Desc d; Marshal.ThrowExceptionForHR(Method<DescDelegate>(a,10)(a,out d));
     IntPtr a3=IntPtr.Zero; var iid=new Guid("645967a4-1392-4310-a798-8053ce3e93fd"); int qhr=Marshal.QueryInterface(a,in iid,out a3);
     Info local=new Info(),nonlocal=new Info(); int lh=qhr,nh=qhr;
     if(qhr>=0) {try {var q=Method<QueryDelegate>(a3,14);lh=q(a3,0,0,out local);nh=q(a3,0,1,out nonlocal);}finally{Marshal.Release(a3);}}
     rows.Add(new {index=i,name=d.Description,vendor=d.Vendor,device=d.Device,luid=String.Format("{0:X8}:{1:X8}",d.Id.High,d.Id.Low),dedicated_bytes=d.DedicatedVideo.ToUInt64(),dedicated_system_bytes=d.DedicatedSystem.ToUInt64(),shared_descriptor_bytes=d.SharedSystem.ToUInt64(),local_hresult=lh,local=local,nonlocal_hresult=nh,nonlocal=nonlocal,scope="QueryVideoMemoryInfo: current diagnostic process, NOT WSL workload usage or guarantee"});
    } finally {Marshal.Release(a);}
   }
  }finally{Marshal.Release(factory);} return rows.ToArray();
 }
}
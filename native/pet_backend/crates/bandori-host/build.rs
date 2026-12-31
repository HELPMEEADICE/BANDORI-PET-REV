use std::env;

fn main() -> std::io::Result<()> {
    if env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        println!("cargo:rerun-if-changed=../../../../logo.ico");
        println!("cargo:rerun-if-changed=app.manifest");
        winresource::WindowsResource::new()
            .set_icon("../../../../logo.ico")
            .set_manifest_file("app.manifest")
            .set("ProductName", "BandoriPet")
            .set("InternalName", "BandoriPet")
            .set("OriginalFilename", "BandoriPet.exe")
            .set("FileDescription", "BandoriPet")
            .compile_for("BandoriPet")?;
    }
    Ok(())
}
